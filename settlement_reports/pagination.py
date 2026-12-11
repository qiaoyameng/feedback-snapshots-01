"""Memory-bounded fragment reads for segmented settlement.

Only the keyset page actually needed is fetched per round trip
(``id > cursor ORDER BY id LIMIT page_size``).  The batch fold keeps counters
instead of retaining every detail row, so a 100,000-row settlement never
materialises the whole table in memory.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional

from databases import Database

DETAIL_FRAGMENT_SQL = (
    "SELECT id AS detail_id, group_id, window_id, amount AS amount, signed "
    "FROM details "
    "WHERE group_id = :group_id AND id > :cursor "
    "ORDER BY id ASC LIMIT :limit"
)


@dataclasses.dataclass
class FragmentTelemetry:
    queries: int = 0
    rows_returned: int = 0
    fragment_sizes: list[int] = dataclasses.field(default_factory=list)
    window_queries: dict[str, int] = dataclasses.field(default_factory=dict)
    window_rows: dict[str, int] = dataclasses.field(default_factory=dict)
    fetch_val_calls: int = 0

    def record_fragment(self, rows: list[Any], window_id: Optional[str] = None) -> None:
        size = len(rows)
        self.queries += 1
        self.rows_returned += size
        self.fragment_sizes.append(size)
        if window_id is not None:
            self.window_queries[window_id] = self.window_queries.get(window_id, 0) + 1
            self.window_rows[window_id] = self.window_rows.get(window_id, 0) + size

    @property
    def max_fragment_rows(self) -> int:
        return max(self.fragment_sizes, default=0)

    def assert_bounded(self, page_size: int) -> None:
        oversized = [size for size in self.fragment_sizes if size > page_size]
        if oversized:
            raise AssertionError(
                f"Fragment reader fetched {oversized} rows above page_size={page_size}"
            )


class KeySetFragmentReader:
    def __init__(self, database: Database, telemetry: Optional[FragmentTelemetry] = None) -> None:
        self.database = database
        self.telemetry = telemetry or FragmentTelemetry()

    async def next_fragment(
        self,
        group_id: str,
        cursor: int,
        page_size: int,
        *,
        window_id: Optional[str] = None,
    ) -> list[Any]:
        rows = await self.database.fetch_all(
            DETAIL_FRAGMENT_SQL,
            {"group_id": group_id, "cursor": cursor, "limit": page_size},
        )
        self.telemetry.record_fragment(rows, window_id=window_id)
        return rows


@dataclasses.dataclass
class WindowAccumulator:
    window_id: str
    group_id: str
    fragments: int = 0
    detail_count: int = 0
    non_null_count: int = 0
    null_count: int = 0
    zero_count: int = 0
    amount_total: int = 0
    last_detail_id: int = 0

    def fold(self, records: list[Any]) -> int:
        for record in records:
            self.detail_count += 1
            detail_id = int(record["detail_id"])
            if detail_id > self.last_detail_id:
                self.last_detail_id = detail_id
            amount = record["amount"]
            if amount is None:
                self.null_count += 1
            else:
                self.non_null_count += 1
                self.amount_total += int(amount)
                if amount == 0:
                    self.zero_count += 1
        if records:
            self.fragments += 1
        return len(records)

    def progress(self) -> dict[str, int]:
        return {
            "fragments": self.fragments,
            "detail_count": self.detail_count,
            "non_null_count": self.non_null_count,
            "null_count": self.null_count,
            "zero_count": self.zero_count,
            "amount_total": self.amount_total,
            "last_detail_id": self.last_detail_id,
        }

    @classmethod
    def from_progress(cls, window_id: str, group_id: str, progress: dict[str, int]) -> "WindowAccumulator":
        return cls(
            window_id=window_id,
            group_id=group_id,
            fragments=int(progress.get("fragments", 0)),
            detail_count=int(progress.get("detail_count", 0)),
            non_null_count=int(progress.get("non_null_count", 0)),
            null_count=int(progress.get("null_count", 0)),
            zero_count=int(progress.get("zero_count", 0)),
            amount_total=int(progress.get("amount_total", 0)),
            last_detail_id=int(progress.get("last_detail_id", 0)),
        )

    def summary_dict(self, receipt_id: str) -> dict[str, Any]:
        # A window with at least one non-null amount has a known total because
        # SQL SUM ignores NULL rows.  A window with no non-null amounts (for
        # example a single NULL detail) stays amount-unknown.
        amount_known = self.non_null_count > 0
        total_state = (
            "unknown"
            if not amount_known
            else "explicit_zero"
            if self.amount_total == 0 and self.zero_count > 0
            else "known"
        )
        if self.detail_count == 0:
            status = "empty"
        elif total_state == "explicit_zero":
            status = "settled_zero"
        elif not amount_known and self.detail_count > 0:
            status = "amount_unknown"
        else:
            status = "settled"
        return {
            "window_id": self.window_id,
            "group_id": self.group_id,
            "status": status,
            "detail_count": self.detail_count,
            "received_detail_count": self.detail_count,
            "non_null_amount_count": self.non_null_count,
            "null_amount_count": self.null_count,
            "zero_amount_count": self.zero_count,
            "amount_total": self.amount_total if amount_known else None,
            "amount_known": amount_known,
            "total_state": total_state,
            "last_detail_id": self.last_detail_id,
            "receipt_id": receipt_id,
        }
