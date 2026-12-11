"""Posting (入账) of settlement reports into the ledger.

* A report whose text amounts break the 8+3 digit rule is rejected as a
  whole: nothing is posted, but historical pages can still be recalculated.
* Re-delivering the same segment of the same revision posts only once;
  independent items with equal amounts each post their own entry.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional, Tuple

import aiosqlite

from .model import KIND_TEXT, Record, Segment, validate_text_amount
from .store import DEFAULT_SEGMENT_SIZE, iter_segments


class ReportRejected(ValueError):
    """Raised when a settlement report fails validation and cannot post."""

    def __init__(self, errors: List[Tuple[int, str]]):
        self.errors = errors
        detail = ", ".join(f"seq {seq}: {reason}" for seq, reason in errors)
        super().__init__(f"settlement report rejected: {detail}")


@dataclass
class RowRecalc:
    seq: int
    id_value: str
    ok: bool
    milli: Optional[int] = None
    error: Optional[str] = None


@dataclass
class ReportRecalc:
    revision: int
    rows: List[RowRecalc] = field(default_factory=list)
    total_milli: int = 0

    @property
    def valid(self) -> bool:
        return all(row.ok for row in self.rows)


def _validate_record(record: Record) -> Optional[str]:
    if record.amount_kind == KIND_TEXT and not validate_text_amount(
        str(record.amount)
    ):
        return f"invalid text amount: {record.amount!r}"
    return None


async def post_segment(db: aiosqlite.Connection, segment: Segment) -> Tuple[int, int]:
    """Post one downloaded segment; returns (posted, skipped) counts.

    Posting is idempotent per (revision, row): a repeated delivery of the
    same segment is skipped, while independent rows always post their own
    entry even when amounts are equal.
    """
    errors = [
        (record.seq, reason)
        for record in segment.rows
        if (reason := _validate_record(record)) is not None
    ]
    if errors:
        raise ReportRejected(errors)
    posted = 0
    skipped = 0
    now = datetime.now(timezone.utc).isoformat()
    for record in segment.rows:
        cursor = await db.execute(
            "INSERT OR IGNORE INTO ledger_entries "
            "(revision, segment_index, row_seq, id_kind, id_value, "
            "amount_milli, posted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                segment.revision,
                segment.index,
                record.seq,
                record.id_kind,
                record.id_value,
                record.posted_milli,
                now,
            ),
        )
        if cursor.rowcount:
            posted += 1
        else:
            skipped += 1
    await db.commit()
    return posted, skipped


async def post_report(
    db: aiosqlite.Connection,
    revision: int,
    segment_size: int = DEFAULT_SEGMENT_SIZE,
) -> Tuple[int, int]:
    """Validate and post a whole revision; rejected reports post nothing."""
    errors: List[Tuple[int, str]] = []
    async for segment in iter_segments(db, revision, segment_size):
        for record in segment.rows:
            reason = _validate_record(record)
            if reason is not None:
                errors.append((record.seq, reason))
    if errors:
        raise ReportRejected(errors)
    posted = 0
    skipped = 0
    async for segment in iter_segments(db, revision, segment_size):
        p, s = await post_segment(db, segment)
        posted += p
        skipped += s
    return posted, skipped


async def recalculate(
    db: aiosqlite.Connection,
    revision: int,
    segment_size: int = DEFAULT_SEGMENT_SIZE,
) -> ReportRecalc:
    """Recompute a revision for historical pages, even if it cannot post."""
    result = ReportRecalc(revision=revision)
    async for segment in iter_segments(db, revision, segment_size):
        for record in segment.rows:
            reason = _validate_record(record)
            if reason is not None:
                result.rows.append(
                    RowRecalc(
                        seq=record.seq,
                        id_value=record.id_value,
                        ok=False,
                        error=reason,
                    )
                )
                continue
            milli = record.posted_milli
            result.total_milli += milli
            result.rows.append(
                RowRecalc(seq=record.seq, id_value=record.id_value, ok=True, milli=milli)
            )
    return result


async def ledger_entries(db: aiosqlite.Connection) -> List[tuple]:
    async with db.execute(
        "SELECT revision, segment_index, row_seq, id_kind, id_value, amount_milli "
        "FROM ledger_entries ORDER BY entry_id"
    ) as cursor:
        return await cursor.fetchall()
