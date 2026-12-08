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

"""The dual ledger itself.

Public accounting rules (the published口径 that both ledgers are audited
against):

1. The receipt-day ledger records each event id exactly once, on the local
   business-zone date when its original publication (``corrseq = 0``) was
   received. Corrections never move or duplicate it, and the original receipt
   date is never rewritten.
2. The business-day ledger records each event id at most once per cell, on the
   local business-zone date of the trusted wire ``time`` on its latest
   confirmed revision. An event whose wire message has no time occupies no
   dated business cell but remains fully queryable in the explicit
   evidence-pending bucket (business day ``None``).
3. A reader can only observe an original publication or a confirmed
   correction: all cell changes of one revision (including the two cells of a
   cross-day correction) become visible together, and a crash mid-way is
   repaired idempotently on recovery.
"""

from __future__ import annotations

import dataclasses
import datetime
from typing import Any
from zoneinfo import ZoneInfo

from cloudevents.ledger.store import Storage
from cloudevents.ledger.wire import (
    ReopenedEnvelope,
    parse_timestamp,
)

#: Transaction phases at which a crash can be injected or observed.
PHASE_JOURNAL_APPENDED = "journal_appended"
PHASE_PENDING_WRITTEN = "pending_written"
PHASE_CELLS_UPDATED = "cells_updated"
PHASE_COMMITTED = "committed"

_PENDING_KEY = "pending"


class StaleRevisionError(ValueError):
    """Raised when a revision's ``corrseq`` is older than the confirmed head."""


@dataclasses.dataclass(frozen=True)
class LedgerEntry:
    """One event as seen at its latest confirmed revision."""

    event_id: str
    seq: int
    receipt_day: str
    business_day: str | None
    wire_time_present: bool
    journal_index: int
    wire_record: dict[str, Any]

    @property
    def evidence_pending(self) -> bool:
        """``True`` when no trusted business time has ever been carried."""
        return self.business_day is None

    def open_envelope(self) -> ReopenedEnvelope:
        """Reopen the exact wire message of this confirmed revision."""
        return ReopenedEnvelope.from_journal_record(self.wire_record)


@dataclasses.dataclass(frozen=True)
class IngestResult:
    """Outcome of handing one wire revision to the ledger."""

    entry: LedgerEntry
    applied: bool
    duplicated: bool


@dataclasses.dataclass(frozen=True)
class AuditReport:
    """Result of independently replaying the journal against the live ledgers."""

    consistent: bool
    event_count: int
    receipt_cells: dict[str, frozenset[str]]
    business_cells: dict[str | None, frozenset[str]]
    evidence_pending: frozenset[str]
    mismatches: tuple[str, ...]


class DualLedger:
    """Two independently queryable ledgers backed by one append-only journal."""

    def __init__(
        self,
        storage: Storage,
        *,
        business_zone: str = "Asia/Shanghai",
    ) -> None:
        self._storage = storage
        self._zone = ZoneInfo(business_zone)

    @property
    def storage(self) -> Storage:
        return self._storage

    @property
    def zone(self) -> ZoneInfo:
        return self._zone

    # ------------------------------------------------------------------
    # Ingestion / revision transactions
    # ------------------------------------------------------------------
    def ingest(
        self,
        envelope: ReopenedEnvelope,
        *,
        receipt_now: datetime.datetime | None = None,
    ) -> IngestResult:
        """Confirm one wire revision (original publication or correction).

        :param envelope: the reopened raw CloudEvents message.
        :param receipt_now: injection point for a deterministic receipt clock;
            defaults to the current UTC time.
        :raises StaleRevisionError: if ``corrseq`` is below the confirmed head.
        """
        if receipt_now is None:
            receipt_now = datetime.datetime.now(datetime.timezone.utc)
        receipt_now = receipt_now.astimezone(datetime.timezone.utc)
        incoming_seq = envelope.corrseq

        with self._storage.lock:
            state = self._storage.get_state(envelope.event_id)
            if state is not None and _PENDING_KEY in state:
                # A previous process stopped mid-transaction; roll it forward
                # before judging the incoming revision.
                self._apply_pending(state)
                state = self._storage.get_state(envelope.event_id)

            is_new = state is None
            head_seq = -1 if is_new else int(state["head_seq"])
            receipt_anchored = (
                False if is_new else state.get("receipt_day") is not None
            )
            is_original = incoming_seq == 0
            # A correction can arrive before its original publication. Such a
            # late seq-0 message only anchors the immutable receipt day; it must
            # never roll the confirmed business head backwards.
            anchor_only = is_original and not receipt_anchored and not is_new

            if is_original and receipt_anchored:
                # Redelivery of an already anchored original publication.
                return IngestResult(
                    entry=self._entry_from_state(state),
                    applied=False,
                    duplicated=True,
                )
            if incoming_seq < head_seq and not anchor_only:
                raise StaleRevisionError(
                    f"Event {envelope.event_id!r} head seq {head_seq} "
                    f"rejects stale revision {incoming_seq}"
                )
            if incoming_seq == head_seq and not anchor_only:
                # Exact redelivery of an already confirmed revision: the query
                # contract is unchanged, so make the replay idempotent.
                return IngestResult(
                    entry=self._entry_from_state(state),
                    applied=False,
                    duplicated=True,
                )

            anchor_receipt = is_original and not receipt_anchored
            if anchor_receipt:
                receipt_day = receipt_now.astimezone(self._zone).date().isoformat()
            elif is_new:
                # Correction seen before its original: receipt day unknown yet.
                receipt_day = None
            else:
                receipt_day = state["receipt_day"]

            business_day = self._business_day(envelope)
            journal_record = {
                "event_id": envelope.event_id,
                "seq": incoming_seq,
                "receipt_at": receipt_now.isoformat(),
                "receipt_day": receipt_day,
                "wire_time_present": envelope.wire_time_present,
                "business_time": (
                    envelope.wire_time().isoformat()
                    if envelope.wire_time_present
                    else None
                ),
                "business_day": business_day,
                "wire": envelope.to_journal_record(),
            }
            journal_index = self._storage.append_journal(journal_record)
            self._storage.crash_now(PHASE_JOURNAL_APPENDED)

            # The business head only advances on a strictly newer revision; an
            # anchor-only original leaves the confirmed business head in place.
            advances_head = incoming_seq > head_seq
            old_business_day = None if is_new else state.get("business_day")
            effective_business_day = (
                business_day if advances_head else old_business_day
            )
            pending = {
                "seq": incoming_seq,
                "journal_index": journal_index,
                "old_business_day": old_business_day,
                "new_business_day": effective_business_day,
                "receipt_day": receipt_day,
                "anchor_receipt": anchor_receipt,
                "advances_head": advances_head,
            }
            if is_new:
                # No confirmed head yet: only the pending marker exists, so a
                # reader cannot observe the half-finished publication.
                state = {
                    "event_id": envelope.event_id,
                    "receipt_day": receipt_day,
                    _PENDING_KEY: pending,
                }
            else:
                state = dict(state)
                state.pop(_PENDING_KEY, None)
                state[_PENDING_KEY] = pending
            self._storage.put_state(state)
            self._storage.crash_now(PHASE_PENDING_WRITTEN)

            # Cell mutations are idempotent, so a later recovery can rerun them.
            if advances_head:
                self._move_business_member(
                    envelope.event_id, old_business_day, effective_business_day
                )
            if anchor_receipt:
                # Only the original publication (seq 0) ever touches the
                # immutable receipt ledger, exactly once.
                self._storage.add_cell_member(
                    Storage.RECEIPT_LEDGER, receipt_day, envelope.event_id
                )
            self._storage.crash_now(PHASE_CELLS_UPDATED)

            # Promote the pending revision to the confirmed head atomically.
            state.pop(_PENDING_KEY, None)
            state["receipt_day"] = receipt_day
            if advances_head:
                state["head_seq"] = incoming_seq
                state["business_day"] = effective_business_day
                state["head_journal_index"] = journal_index
            self._storage.put_state(state)
            self._storage.crash_now(PHASE_COMMITTED)

            return IngestResult(
                entry=self._entry_from_state(state),
                applied=True,
                duplicated=False,
            )

    def _move_business_member(
        self,
        event_id: str,
        old_day: str | None,
        new_day: str | None,
    ) -> None:
        # The None bucket is a real cell (evidence-pending), so membership is
        # removed from it exactly like any dated cell; the op is idempotent.
        self._storage.remove_cell_member(
            Storage.BUSINESS_LEDGER, old_day, event_id
        )
        if new_day is not None:
            self._storage.add_cell_member(
                Storage.BUSINESS_LEDGER, new_day, event_id
            )
        else:
            # Evidence-pending events stay queryable in the explicit None bucket.
            self._storage.add_cell_member(
                Storage.BUSINESS_LEDGER, None, event_id
            )

    def _business_day(self, envelope: ReopenedEnvelope) -> str | None:
        wire_time = envelope.wire_time()
        if wire_time is None:
            return None
        return wire_time.astimezone(self._zone).date().isoformat()

    # ------------------------------------------------------------------
    # Queries: each call sees one confirmed snapshot under the storage lock
    # ------------------------------------------------------------------
    def query_receipt_day(self, day: str) -> frozenset[str]:
        """Event ids booked on ``day`` in the immutable receipt-day ledger."""
        with self._storage.lock:
            return self._storage.get_cell(Storage.RECEIPT_LEDGER, day)

    def query_business_day(self, day: str) -> frozenset[str]:
        """Event ids booked on dated ``day`` at their latest confirmed revision."""
        with self._storage.lock:
            return self._storage.get_cell(Storage.BUSINESS_LEDGER, day)

    def query_business_days(self, days: list[str]) -> dict[str, frozenset[str]]:
        """Read several business cells in one confirmed snapshot.

        A single lock acquisition means a correction cannot land between two
        cell reads: the returned mapping always reflects one committed
        revision, never a mix of two revisions (the "both cells flipped
        together" guarantee).
        """
        with self._storage.lock:
            return {
                day: self._storage.get_cell(Storage.BUSINESS_LEDGER, day)
                for day in days
            }

    def query_receipt_days(self, days: list[str]) -> dict[str, frozenset[str]]:
        """Read several receipt cells in one confirmed snapshot."""
        with self._storage.lock:
            return {
                day: self._storage.get_cell(Storage.RECEIPT_LEDGER, day)
                for day in days
            }

    def query_evidence_pending(self) -> frozenset[str]:
        """Events with no trusted business time on any confirmed revision."""
        with self._storage.lock:
            return self._storage.get_cell(Storage.BUSINESS_LEDGER, None)

    def get_entry(self, event_id: str) -> LedgerEntry | None:
        """Return the latest confirmed entry for one event, if known.

        While a crashed transaction leaves a pending marker, the previous
        confirmed head fields remain in place, so readers keep seeing the last
        original publication or confirmed correction rather than a partial one.
        """
        with self._storage.lock:
            state = self._storage.get_state(event_id)
            if state is None or "head_journal_index" not in state:
                # Unknown event, or one whose original publication is still
                # caught in an uncommitted transaction: never expose a partial.
                return None
            return self._entry_from_state(state)

    def known_event_ids(self) -> frozenset[str]:
        with self._storage.lock:
            return frozenset(
                record["event_id"] for record in self._storage.iter_journal()
            )

    # ------------------------------------------------------------------
    # Crash recovery and independent audit
    # ------------------------------------------------------------------
    def recover(self) -> int:
        """Repair transactions interrupted before commit.

        Each event's expected confirmed state is derived deterministically from
        its own append-ordered journal records (highest ``corrseq`` owns the
        business head; the seq-0 record, even if it arrived late, owns the
        immutable receipt anchor). Live cells are then converged idempotently.
        A fully healthy ledger needs no repair and reports zero.

        :returns: number of events whose state had to be repaired.
        """
        repaired = 0
        with self._storage.lock:
            journal = self._storage.iter_journal()
            records_by_id: dict[str, list[tuple[int, dict]]] = {}
            for index, record in enumerate(journal):
                records_by_id.setdefault(record["event_id"], []).append(
                    (index, record)
                )

            for event_id, records in records_by_id.items():
                current = self._storage.get_state(event_id)
                had_pending = current is not None and _PENDING_KEY in current
                expected = self._expected_state(event_id, records)
                if had_pending or not self._state_matches(current, expected):
                    self._converge_cells(current, expected)
                    self._storage.put_state(expected)
                    repaired += 1
        return repaired

    @staticmethod
    def _expected_state(
        event_id: str, records: list[tuple[int, dict]]
    ) -> dict:
        ordered = sorted(records, key=lambda item: item[0])
        head_index, head = max(
            ordered, key=lambda item: int(item[1]["seq"])
        )
        receipt_day = None
        for _, record in ordered:
            if int(record["seq"]) == 0:
                receipt_day = record["receipt_day"]
                break
        return {
            "event_id": event_id,
            "receipt_day": receipt_day,
            "head_seq": int(head["seq"]),
            "business_day": head["business_day"],
            "head_journal_index": head_index,
        }

    @staticmethod
    def _state_matches(current: dict | None, expected: dict) -> bool:
        if current is None or _PENDING_KEY in current:
            return False
        return (
            current.get("head_seq") == expected["head_seq"]
            and current.get("head_journal_index")
            == expected["head_journal_index"]
            and current.get("business_day") == expected["business_day"]
            and current.get("receipt_day") == expected["receipt_day"]
        )

    def _converge_cells(self, current: dict | None, expected: dict) -> None:
        event_id = expected["event_id"]
        old_business = None if current is None else current.get("business_day")
        self._move_business_member(
            event_id, old_business, expected["business_day"]
        )
        if expected["receipt_day"] is not None:
            self._storage.add_cell_member(
                Storage.RECEIPT_LEDGER, expected["receipt_day"], event_id
            )

    def _apply_pending(self, state: dict) -> None:
        event_id = state["event_id"]
        pending = state[_PENDING_KEY]
        if pending["advances_head"]:
            self._move_business_member(
                event_id,
                pending["old_business_day"],
                pending["new_business_day"],
            )
        if pending["anchor_receipt"]:
            self._storage.add_cell_member(
                Storage.RECEIPT_LEDGER, pending["receipt_day"], event_id
            )
        state = dict(state)
        state.pop(_PENDING_KEY, None)
        state["receipt_day"] = pending["receipt_day"]
        if pending["advances_head"]:
            state["head_seq"] = pending["seq"]
            state["business_day"] = pending["new_business_day"]
            state["head_journal_index"] = pending["journal_index"]
        self._storage.put_state(state)

    def audit(self) -> AuditReport:
        """Replay the whole journal independently and compare to live cells."""
        with self._storage.lock:
            journal = self._storage.iter_journal()
            receipt_cells: dict[str, set[str]] = {}
            head_seq: dict[str, int] = {}
            head_business: dict[str, str | None] = {}
            receipt_anchor: dict[str, str | None] = {}

            for record in journal:
                event_id = record["event_id"]
                seq = int(record["seq"])
                if seq == 0:
                    # Only the original publication anchors the receipt day,
                    # even if a correction was physically received first.
                    receipt_anchor[event_id] = record["receipt_day"]
                if event_id not in head_seq or seq > head_seq[event_id]:
                    head_seq[event_id] = seq
                    head_business[event_id] = record["business_day"]
                receipt_anchor.setdefault(event_id, None)

            for event_id, day in receipt_anchor.items():
                if day is not None:
                    receipt_cells.setdefault(day, set()).add(event_id)

            expected_business_raw: dict[str | None, set[str]] = {}
            for event_id, day in head_business.items():
                expected_business_raw.setdefault(day, set()).add(event_id)

            mismatches: list[str] = []
            expected_receipt: dict[str, frozenset[str]] = {
                day: frozenset(ids) for day, ids in receipt_cells.items()
            }
            live_receipt = self._storage.iter_cells(Storage.RECEIPT_LEDGER)
            for day in set(expected_receipt) | set(live_receipt):
                if expected_receipt.get(day, frozenset()) != live_receipt.get(
                    day, frozenset()
                ):
                    mismatches.append(
                        f"receipt cell {day}: journal "
                        f"{sorted(expected_receipt.get(day, frozenset()))} "
                        f"!= live {sorted(live_receipt.get(day, frozenset()))}"
                    )

            expected_business: dict[str | None, frozenset[str]] = {
                day: frozenset(ids) for day, ids in expected_business_raw.items()
            }
            live_business = self._storage.iter_cells(Storage.BUSINESS_LEDGER)
            for day in set(expected_business) | set(live_business):
                if expected_business.get(day, frozenset()) != live_business.get(
                    day, frozenset()
                ):
                    label = "evidence-pending" if day is None else day
                    mismatches.append(
                        f"business cell {label}: journal "
                        f"{sorted(expected_business.get(day, frozenset()))} "
                        f"!= live {sorted(live_business.get(day, frozenset()))}"
                    )

            evidence_pending = frozenset(
                event_id
                for event_id, day in head_business.items()
                if day is None
            )
            if evidence_pending != self.query_evidence_pending():
                mismatches.append("evidence-pending set diverges from journal replay")

            if len(head_seq) != len(receipt_anchor):
                mismatches.append("event count diverges from journal replay")

            return AuditReport(
                consistent=not mismatches,
                event_count=len(head_seq),
                receipt_cells={
                    day: frozenset(ids) for day, ids in receipt_cells.items()
                },
                business_cells={
                    day: frozenset(ids) for day, ids in expected_business.items()
                },
                evidence_pending=evidence_pending,
                mismatches=tuple(mismatches),
            )

    def rebuild_into(self, target: Storage) -> "DualLedger":
        """Replay this ledger's journal into blank ``target`` storage.

        This is the reference cost of rebuilding a year table from scratch,
        used to quantify that point corrections touch far fewer storage
        accesses.
        """
        with self._storage.lock:
            journal = self._storage.iter_journal()
        rebuilt = DualLedger(target, business_zone=str(self._zone.key))
        for record in journal:
            envelope = ReopenedEnvelope.from_journal_record(record["wire"])
            receipt_at = parse_timestamp(record["receipt_at"])
            rebuilt.ingest(envelope, receipt_now=receipt_at)
        return rebuilt

    def _entry_from_state(self, state: dict) -> LedgerEntry:
        journal_index = int(state["head_journal_index"])
        record = self._storage.get_journal_record(journal_index)
        return LedgerEntry(
            event_id=state["event_id"],
            seq=int(state["head_seq"]),
            receipt_day=state["receipt_day"],
            business_day=state.get("business_day"),
            wire_time_present=bool(record["wire_time_present"]),
            journal_index=journal_index,
            wire_record=record["wire"],
        )
