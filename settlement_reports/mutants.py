"""Deliberately faulty analyzer variants used as negative controls.

Each mutant reproduces one of the three failure classes the regression must
be able to catch (plus the shared-alias zero loss).  The same validators used
by the positive scenarios are run against these artifacts; a mutation probe is
recorded as caught only when the validator rejects the mutant.
"""

from __future__ import annotations

from typing import Any, Optional

from databases import Database

from .new_exit import AGGREGATE_SQL
from .old_exit import render_legacy_scalar


def buggy_zero_cleanup(value: Any) -> str:
    """Legacy 'cleanup' that treats falsy ``0`` like missing data."""
    return "" if not value else str(value)


async def mutant_empty_aggregate_as_detail(database: Database, group_id: str) -> dict[str, Any]:
    """Bug: the single aggregate row is appended as a signed detail row.

    This turns C's true state (zero detail rows + one aggregate count=0 row)
    into a fake one-detail settlement.
    """
    aggregate = await database.fetch_one(AGGREGATE_SQL, {"group_id": group_id})
    aggregate_count = int(aggregate["detail_count"]) if aggregate is not None else 0
    aggregate_total = aggregate["amount_total"] if aggregate is not None else None
    return {
        "group_id": group_id,
        "status": "settled",
        "detail_query_returned_rows": 1,
        "aggregate_row_returned": True,
        "details": [
            {
                "detail_id": None,
                "group_id": group_id,
                "amount": aggregate_total if aggregate_total is not None else aggregate_count,
                "amount_state": "known",
                "signed": True,
            }
        ],
        "received_detail_count": 1,
        "amount_total": aggregate_total,
        "amount_known": aggregate_total is not None,
        "total_state": "known",
    }


async def mutant_cross_version_pages(db_path: str) -> dict[str, Any]:
    """Bug: every page opens a fresh snapshot, so a mid-run commit leaks into
    the first official report (cross-version page stitching)."""
    url = f"sqlite+aiosqlite:///{db_path}"
    import sqlite3

    connection = sqlite3.connect(db_path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS details ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT, "
            "amount INTEGER, signed INTEGER DEFAULT 1)"
        )
        connection.execute("DELETE FROM details WHERE group_id='MP'")
        connection.executemany(
            "INSERT INTO details(group_id, amount, signed) VALUES ('MP', ?, 1)",
            [(1,), (2,), (3,)],
        )
        connection.commit()
    finally:
        connection.close()

    reader = Database(url, timeout=30)
    writer = Database(url, timeout=30)
    await reader.connect()
    await writer.connect()
    try:
        page_one = await reader.fetch_all(
            "SELECT id AS detail_id, amount AS amount FROM details "
            "WHERE group_id='MP' AND id > :c ORDER BY id LIMIT :n",
            {"c": 0, "n": 2},
        )
        await writer.execute(
            "INSERT INTO details(group_id, amount, signed) VALUES ('MP', 7, 1)"
        )
        cursor = int(page_one[-1]["detail_id"])
        page_two = await reader.fetch_all(
            "SELECT id AS detail_id, amount AS amount FROM details "
            "WHERE group_id='MP' AND id > :c ORDER BY id LIMIT :n",
            {"c": cursor, "n": 2},
        )
        pages = [
            {"page": 1, "row_count": len(page_one), "detail_ids": [r["detail_id"] for r in page_one]},
            {"page": 2, "row_count": len(page_two), "detail_ids": [r["detail_id"] for r in page_two]},
        ]
        amounts = [int(record["amount"]) for record in (*page_one, *page_two)]
        return {
            "groups": {"MP": {"details": [{"amount": amount} for amount in amounts]}},
            "pages": pages,
            "amounts": amounts,
        }
    finally:
        await reader.disconnect()
        await writer.disconnect()


class BuggyClaimLedger:
    """Claim ledger that never enforces the unique claim key."""

    def __init__(self) -> None:
        self.rows: list[dict[str, str]] = []

    def claim(self, claim_key: str, receipt_id: str) -> dict[str, str]:
        row = {"claim_key": claim_key, "receipt_id": receipt_id}
        self.rows.append(row)
        return row


def mutant_shared_alias_scalar_value() -> dict[str, Any]:
    """Bug: scalar cell goes through truthy cleanup on the shared alias."""
    raw_zero: Optional[int] = 0
    return {
        "group_id": "DA",
        "amount_raw": buggy_zero_cleanup(raw_zero),
        "amount_cell": buggy_zero_cleanup(raw_zero),
    }
