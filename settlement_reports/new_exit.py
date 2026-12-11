"""New analyzer exit: multi-column reads -> settlement JSON + status receipt.

The structured exit reads detail rows and one aggregate row as separate query
channels, classifies the explicit zero / unknown-NULL / empty states, and
hands back a :class:`~settlement_reports.receipt.StatusReceipt` that can be
serialised to disk and reopened independently of the live database.
"""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any, Awaitable, Callable, Optional

from databases import Database

from .model import (
    EXIT_STRUCTURED,
    GroupSettlement,
    classify_group,
    query_fingerprint,
)
from .pagination import KeySetFragmentReader, FragmentTelemetry
from .receipt import ReceiptStore, StatusReceipt

DETAIL_SQL = (
    "SELECT id AS detail_id, group_id, amount AS amount, signed "
    "FROM details WHERE group_id = :group_id ORDER BY id ASC"
)
AGGREGATE_SQL = (
    "SELECT COUNT(*) AS detail_count, "
    "COUNT(amount) AS non_null_amount_count, "
    "SUM(amount) AS amount_total "
    "FROM details WHERE group_id = :group_id"
)
SNAPSHOT_MAX_ID_SQL = (
    "SELECT MAX(id) FROM details WHERE group_id = :group_id"
)

BetweenPagesHook = Callable[[int], Awaitable[None]]


class NewStructuredExit:
    def __init__(
        self,
        database: Database,
        store: Optional[ReceiptStore] = None,
        source_label: Optional[dict[str, Any]] = None,
    ) -> None:
        self.database = database
        self.store = store
        self.source_label = source_label or {}

    async def fetch_detail_records(self, group_id: str) -> list[Any]:
        return await self.database.fetch_all(DETAIL_SQL, {"group_id": group_id})

    async def fetch_aggregate_record(self, group_id: str) -> Optional[Any]:
        return await self.database.fetch_one(AGGREGATE_SQL, {"group_id": group_id})

    async def build_group_settlement(self, group_id: str) -> GroupSettlement:
        details = await self.fetch_detail_records(group_id)
        aggregate = await self.fetch_aggregate_record(group_id)
        fingerprint = query_fingerprint(
            "group_settlement",
            DETAIL_SQL + " | " + AGGREGATE_SQL,
            {"group_id": group_id},
        )
        return classify_group(group_id, details, aggregate, fingerprint)

    def _source_info(self) -> dict[str, Any]:
        info = {
            "dialect": self.database.url.dialect,
            "driver": self.database.url.driver or "sqlite",
            "database": self.database.url.database,
        }
        info.update(self.source_label)
        return info

    async def build_report(
        self,
        group_ids: list[str],
        *,
        receipt: Optional[StatusReceipt] = None,
        status: str = "complete",
        extra_snapshot: Optional[dict[str, Any]] = None,
        persist: bool = True,
    ) -> StatusReceipt:
        receipt = receipt or StatusReceipt(exit=EXIT_STRUCTURED)
        receipt.exit = EXIT_STRUCTURED
        receipt.source = self._source_info()
        receipt.status = status
        if extra_snapshot:
            receipt.snapshot.update(extra_snapshot)

        for group_id in group_ids:
            settlement = await self.build_group_settlement(group_id)
            receipt.groups[group_id] = settlement.to_dict()

        if persist and self.store is not None:
            self.store.save(receipt)
        elif persist:
            receipt.write(self._default_receipt_dir())
        return receipt

    def _default_receipt_dir(self) -> pathlib.Path:
        return pathlib.Path.cwd() / "receipts"


async def build_dual_exit_bundle(
    database: Database,
    scalar_group_id: str,
    structured_group_id: str,
    store: Optional[ReceiptStore] = None,
) -> dict[str, Any]:
    """Run the scalar and multi-column exits concurrently.

    The two groups share the identical alias ``amount`` but are consumed through
    different exits on independent tasks/connections.  Each result is kept in
    its own channel; no alias or row mapping is shared.
    """
    from .old_exit import OldScalarExit

    old_exit = OldScalarExit(database)
    new_exit = NewStructuredExit(database, store=store)

    scalar_report, structured_settlement = await asyncio.gather(
        old_exit.build_group_report(scalar_group_id),
        new_exit.build_group_settlement(structured_group_id),
    )
    return {
        "scalar_group_id": scalar_group_id,
        "structured_group_id": structured_group_id,
        "shared_alias": "amount",
        "scalar": scalar_report.to_dict(),
        "structured": structured_settlement.to_dict(),
    }


async def build_snapshot_paged_report(
    database: Database,
    group_id: str,
    *,
    page_size: int,
    store: ReceiptStore,
    between_pages: Optional[BetweenPagesHook] = None,
    receipt: Optional[StatusReceipt] = None,
    telemetry: Optional[FragmentTelemetry] = None,
) -> tuple[StatusReceipt, FragmentTelemetry]:
    """Build one official report whose pages share one DB snapshot.

    All page reads plus the aggregate and the snapshot marker run inside a
    single ``BEGIN`` transaction on one connection.  A commit made by another
    connection between page fetches is therefore invisible to this report; a
    later report starts a fresh snapshot and sees the new row.
    """
    telemetry = telemetry or FragmentTelemetry()
    reader = KeySetFragmentReader(database, telemetry)
    receipt = receipt or StatusReceipt(exit=EXIT_STRUCTURED)
    receipt.source = {
        "dialect": database.url.dialect,
        "driver": database.url.driver or "sqlite",
        "database": database.url.database,
        "page_size": page_size,
    }

    pages: list[dict[str, Any]] = []
    collected_records: list[Any] = []
    cursor = 0
    page_number = 0

    async with database.transaction():
        snapshot_max_id = await database.fetch_val(
            SNAPSHOT_MAX_ID_SQL, {"group_id": group_id}
        )
        aggregate_record = await database.fetch_one(AGGREGATE_SQL, {"group_id": group_id})

        while True:
            fragment = await reader.next_fragment(
                group_id, cursor, page_size, window_id=group_id
            )
            if not fragment:
                break
            page_number += 1
            page_ids = [int(record["detail_id"]) for record in fragment]
            pages.append(
                {
                    "page": page_number,
                    "cursor_before": cursor,
                    "cursor_after": page_ids[-1],
                    "row_count": len(fragment),
                    "detail_ids": page_ids,
                }
            )
            collected_records.extend(fragment)
            cursor = page_ids[-1]

            if between_pages is not None and page_number == 1:
                await between_pages(page_number)

        fingerprint = query_fingerprint(
            "snapshot_paged_group", DETAIL_SQL + " | " + AGGREGATE_SQL,
            {"group_id": group_id, "page_size": page_size},
        )
        settlement = classify_group(group_id, collected_records, aggregate_record, fingerprint)
        receipt.groups[group_id] = settlement.to_dict()
        receipt.pages = pages
        receipt.snapshot = {
            "mode": "single_transaction",
            "isolation": "sqlite_deferred_snapshot",
            "group_max_detail_id_at_first_read": int(snapshot_max_id or 0),
            "page_count": page_number,
            "page_size": page_size,
        }
        receipt.status = "complete"

    store.save(receipt)
    return receipt, telemetry
