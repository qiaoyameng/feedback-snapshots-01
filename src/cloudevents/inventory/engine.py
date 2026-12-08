#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Scope-aware inventory recovery engine.

Recovery never trusts arrival order.  For every approved scope it replays the
durable, authorized event log ordered by sequence number:

* the newest authorized manifest is the only valid baseline — a late older
  manifest can never overwrite newer deltas;
* a scope is materialised only when every page of that manifest has arrived
  and was signed by an authorized source;
* deltas newer than the baseline are applied exactly once, in sequence order,
  including deletions;
* incomplete or unauthorized scopes are left completely untouched, so rows
  lacking a valid proof are never deleted or modified.

Each scope is rewritten in its own transaction, giving partial-scope repair
cost proportional to that scope rather than to the whole inventory.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .errors import InvalidEventError
from .events import parse_http_event
from .model import (
    DeltaOp,
    EventType,
    LedgerRow,
    PublishedReceipt,
    Receipt,
    ReceivedEvent,
    RecoveryReport,
    ScopeKey,
    snapshot_hash,
)
from .store import Store

MANIFEST_TYPE = EventType.MANIFEST.value
PAGE_TYPE = EventType.PAGE.value
DELTA_TYPE = EventType.DELTA.value


class InventoryService:
    """Ingests proofs and recovers per-scope inventory from the durable log."""

    def __init__(self, store: Store) -> None:
        self.store = store

    # -- authorization -----------------------------------------------------

    def grant(self, source: str, warehouse: str, category: str) -> None:
        self.store.grant(source, warehouse, category)

    def is_authorized(self, source: str, scope: ScopeKey) -> bool:
        return self.store.is_authorized(source, scope.warehouse, scope.category)

    # -- ingestion ---------------------------------------------------------

    def ingest_http(self, headers: Mapping[str, str], body: bytes) -> Receipt:
        """Validate an HTTP CloudEvent through the SDK and durably receipt it."""
        received = parse_http_event(headers, body)
        return self.ingest(received)

    def ingest(self, received: ReceivedEvent) -> Receipt:
        existing = self.store.has_event(received.event_id)
        if existing is not None:
            return Receipt(
                event_id=received.event_id,
                receipt_hash=received.receipt_hash,
                event_type=received.event_type.value,
                warehouse=received.scope.warehouse,
                category=received.scope.category,
                sequence=received.sequence,
                mode=received.mode.value,
                duplicated=True,
                authorized=bool(existing["authorized"]),
            )

        authorized = self.is_authorized(received.source, received.scope)
        receipt = Receipt(
            event_id=received.event_id,
            receipt_hash=received.receipt_hash,
            event_type=received.event_type.value,
            warehouse=received.scope.warehouse,
            category=received.scope.category,
            sequence=received.sequence,
            mode=received.mode.value,
            authorized=authorized,
        )

        before = f"before_receipt:{received.event_id}"
        after = f"after_receipt:{received.event_id}"
        with self.store.transaction():
            self.store.append_event(received, authorized)
            self.store.insert_receipt(receipt)
            # A crash here rolls the whole receipt transaction back.
            self.store.fire_checkpoint(before)
        # The receipt is now durable; a crash here must not duplicate it.
        self.store.fire_checkpoint(after)
        return receipt

    # -- recovery ----------------------------------------------------------

    def recover(self, scopes: Sequence[ScopeKey] | None = None) -> RecoveryReport:
        """Replay the log and materialize every eligible approved scope.

        :param scopes: optional explicit scope filter; defaults to every scope
            present in the durable event log.
        """
        targets = scopes or [ScopeKey(*pair) for pair in self.store.known_scopes()]
        report = RecoveryReport()

        for scope in targets:
            self._recover_scope(scope, report)
        return report

    def _load_events(self, scope: ScopeKey) -> dict[str, list[Any]]:
        return self.store.scope_events(scope.warehouse, scope.category)

    def _recover_scope(self, scope: ScopeKey, report: RecoveryReport) -> None:
        grouped = self._load_events(scope)
        manifests = [row for row in grouped[MANIFEST_TYPE] if row["authorized"]]
        if not manifests:
            report.skipped_unauthorized.append(scope)
            return

        manifest = max(manifests, key=lambda row: (row["seq"], row["rid"]))
        manifest_payload = json.loads(manifest["payload"])
        page_count = manifest_payload["page_count"]

        pages = [
            row
            for row in grouped[PAGE_TYPE]
            if row["authorized"]
            and json.loads(row["payload"]).get("manifest_id") == manifest["event_id"]
        ]
        page_numbers = sorted(
            {json.loads(row["payload"])["page"] for row in pages}
        )
        complete = page_numbers == list(range(1, page_count + 1))
        if not complete:
            report.skipped_incomplete.append(scope)
            return

        state_row = self.store.get_scope_state(scope.warehouse, scope.category)
        if (
            state_row is not None
            and state_row["complete"]
            and state_row["manifest_event_id"] == manifest["event_id"]
            and state_row["last_seq"]
            >= max(
                [row["seq"] for row in grouped[DELTA_TYPE] if row["authorized"]]
                + [manifest["seq"]]
            )
        ):
            report.up_to_date_scopes.append(scope)
            return

        self._materialize_scope(scope, manifest, pages, grouped[DELTA_TYPE], report)

    def _materialize_scope(
        self,
        scope: ScopeKey,
        manifest: Any,
        pages: list[Any],
        all_deltas: list[Any],
        report: RecoveryReport,
    ) -> None:
        baseline: dict[str, LedgerRow] = {}
        for page in sorted(pages, key=lambda row: (row["seq"], row["rid"])):
            payload = json.loads(page["payload"])
            for item in payload["items"]:
                baseline[item["sku"]] = LedgerRow(
                    warehouse=scope.warehouse,
                    category=scope.category,
                    sku=item["sku"],
                    quantity=item["quantity"],
                    basis="page",
                    last_event_id=page["event_id"],
                    last_sequence=page["seq"],
                )

        deltas = [
            row
            for row in all_deltas
            if row["authorized"] and row["seq"] > manifest["seq"]
        ]
        deltas_applied = 0
        rows_deleted = 0

        with self.store.transaction():
            self.store.delete_scope_ledger(scope.warehouse, scope.category)
            self.store.clear_scope_deltas(scope.warehouse, scope.category)

            current = dict(baseline)
            for delta in sorted(deltas, key=lambda row: (row["seq"], row["rid"])):
                if self.store.delta_applied(
                    scope.warehouse, scope.category, delta["event_id"]
                ):
                    continue
                payload = json.loads(delta["payload"])
                for op in payload["ops"]:
                    if op["op"] == DeltaOp.UPSERT.value:
                        current[op["sku"]] = LedgerRow(
                            warehouse=scope.warehouse,
                            category=scope.category,
                            sku=op["sku"],
                            quantity=op["quantity"],
                            basis="delta",
                            last_event_id=delta["event_id"],
                            last_sequence=delta["seq"],
                        )
                    else:
                        if op["sku"] in current:
                            rows_deleted += 1
                        current.pop(op["sku"], None)
                self.store.record_delta(
                    scope.warehouse,
                    scope.category,
                    delta["event_id"],
                    delta["seq"],
                )
                deltas_applied += 1

            for row in current.values():
                self.store.insert_ledger_row(row)

            self.store.upsert_scope_state(
                {
                    "warehouse": scope.warehouse,
                    "category": scope.category,
                    "manifest_event_id": manifest["event_id"],
                    "manifest_seq": manifest["seq"],
                    "page_count": json.loads(manifest["payload"])["page_count"],
                    "complete": True,
                    "authorized": True,
                    "last_basis": "manifest+pages+deltas",
                    "last_seq": max(
                        [row["seq"] for row in deltas] + [manifest["seq"]]
                    ),
                    "last_event_id": (
                        deltas[-1]["event_id"] if deltas else manifest["event_id"]
                    ),
                }
            )

        report.materialized_scopes.append(scope)
        report.deltas_applied += deltas_applied
        report.rows_deleted += rows_deleted

    # -- reads -------------------------------------------------------------

    def scope_rows(self, scope: ScopeKey) -> list[LedgerRow]:
        return self.store.scope_ledger(scope.warehouse, scope.category)

    def all_rows(self) -> list[LedgerRow]:
        return self.store.all_ledger()

    def receipt(self, event_id: str) -> Receipt | None:
        row = self.store.get_receipt(event_id)
        if row is None:
            return None
        return Receipt(
            event_id=row["event_id"],
            receipt_hash=row["receipt_hash"],
            event_type=row["event_type"],
            warehouse=row["warehouse"],
            category=row["category"],
            sequence=row["seq"],
            mode=row["mode"],
            duplicated=bool(row["duplicated"]),
            authorized=bool(row["authorized"]),
            superseded=bool(row["superseded"]),
        )

    # -- publishing --------------------------------------------------------

    def publish_snapshot(self, label: str) -> PublishedReceipt:
        rows = self.store.all_ledger()
        scopes = {(row.warehouse, row.category) for row in rows}
        receipt_hash = snapshot_hash(rows, label)
        with self.store.transaction():
            self.store.insert_snapshot(receipt_hash, label, len(scopes), rows)
        return PublishedReceipt(
            receipt_hash=receipt_hash,
            label=label,
            scope_count=len(scopes),
            row_count=len(rows),
            created_at=self.store.get_snapshot(receipt_hash)["created_at"],
        )

    def reopen_snapshot(self, receipt_hash: str) -> list[LedgerRow]:
        record = self.store.get_snapshot(receipt_hash)
        if record is None:
            raise InvalidEventError(f"unknown snapshot receipt {receipt_hash!r}")
        return self.store.snapshot_rows(receipt_hash)
