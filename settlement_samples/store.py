"""Async storage layer for the settlement samples, built on aiosqlite.

Holds the live contracts table, immutable per-revision snapshots used by
both export products, and the ledger that settlement reports post into.
"""

from datetime import datetime, timezone
from typing import AsyncIterator, Optional, Union

import aiosqlite

from .model import KIND_INTEGER, KIND_TEXT, UNIT_FEN, UNIT_YUAN, Record, Segment

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    seq INTEGER PRIMARY KEY,
    id_kind TEXT NOT NULL CHECK (id_kind IN ('text', 'integer')),
    id_value TEXT NOT NULL,
    amount_kind TEXT NOT NULL CHECK (amount_kind IN ('text', 'integer')),
    amount_text TEXT,
    amount_fen INTEGER,
    note TEXT
);
CREATE TABLE IF NOT EXISTS revisions (
    revision INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS revision_rows (
    revision INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    id_kind TEXT NOT NULL,
    id_value TEXT NOT NULL,
    amount_kind TEXT NOT NULL,
    amount_text TEXT,
    amount_fen INTEGER,
    note TEXT,
    PRIMARY KEY (revision, seq)
);
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id INTEGER PRIMARY KEY,
    revision INTEGER NOT NULL,
    segment_index INTEGER NOT NULL,
    row_seq INTEGER NOT NULL,
    id_kind TEXT NOT NULL,
    id_value TEXT NOT NULL,
    amount_milli INTEGER NOT NULL,
    posted_at TEXT NOT NULL,
    UNIQUE (revision, row_seq)
);
"""

DEFAULT_SEGMENT_SIZE = 1000


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db(db: aiosqlite.Connection) -> None:
    await db.executescript(SCHEMA)
    await db.commit()


async def add_contract(
    db: aiosqlite.Connection,
    id_kind: str,
    id_value: Union[str, int],
    amount_kind: str,
    amount: Union[str, int],
    note: Optional[str] = None,
) -> int:
    """Insert one contract row, keeping the source id/amount types.

    ``id_kind`` is "text" or "integer"; ``amount_kind`` "text" carries a yuan
    text amount, "integer" carries a fen integer amount.
    """
    if id_kind == KIND_INTEGER:
        id_value = str(int(id_value))
    else:
        id_value = str(id_value)
    amount_text = str(amount) if amount_kind == KIND_TEXT else None
    amount_fen = int(amount) if amount_kind == KIND_INTEGER else None
    cursor = await db.execute(
        "INSERT INTO contracts "
        "(id_kind, id_value, amount_kind, amount_text, amount_fen, note) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (id_kind, id_value, amount_kind, amount_text, amount_fen, note),
    )
    await db.commit()
    return cursor.lastrowid or 0


async def update_contract_amount(
    db: aiosqlite.Connection, seq: int, amount: Union[str, int]
) -> None:
    """Update the live amount of one row; published revisions are unaffected."""
    async with db.execute(
        "SELECT amount_kind FROM contracts WHERE seq = ?", (seq,)
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise KeyError(f"no contract with seq {seq}")
    if row[0] == KIND_TEXT:
        await db.execute(
            "UPDATE contracts SET amount_text = ? WHERE seq = ?", (str(amount), seq)
        )
    else:
        await db.execute(
            "UPDATE contracts SET amount_fen = ? WHERE seq = ?", (int(amount), seq)
        )
    await db.commit()


async def publish_revision(db: aiosqlite.Connection) -> int:
    """Snapshot the live contracts into a new immutable revision."""
    async with db.execute(
        "SELECT COALESCE(MAX(revision), 0) + 1 FROM revisions"
    ) as cursor:
        row = await cursor.fetchone()
        revision = int(row[0]) if row else 1
    await db.execute(
        "INSERT INTO revisions (revision, created_at) VALUES (?, ?)",
        (revision, _utcnow()),
    )
    await db.execute(
        "INSERT INTO revision_rows "
        "(revision, seq, id_kind, id_value, amount_kind, "
        "amount_text, amount_fen, note) "
        "SELECT ?, seq, id_kind, id_value, amount_kind, "
        "amount_text, amount_fen, note FROM contracts ORDER BY seq",
        (revision,),
    )
    await db.commit()
    return revision


def _to_record(row: tuple) -> Record:
    revision, seq, id_kind, id_value, amount_kind, amount_text, amount_fen, note = row
    if amount_kind == KIND_TEXT:
        amount: Union[str, int] = amount_text
        unit = UNIT_YUAN
    else:
        amount = amount_fen
        unit = UNIT_FEN
    return Record(
        seq=seq,
        id_kind=id_kind,
        id_value=id_value,
        amount_kind=amount_kind,
        amount=amount,
        unit=unit,
        note=note,
    )


async def count_revision_rows(db: aiosqlite.Connection, revision: int) -> int:
    async with db.execute(
        "SELECT COUNT(*) FROM revision_rows WHERE revision = ?", (revision,)
    ) as cursor:
        row = await cursor.fetchone()
        return int(row[0]) if row else 0


async def iter_segments(
    db: aiosqlite.Connection,
    revision: int,
    segment_size: int = DEFAULT_SEGMENT_SIZE,
) -> AsyncIterator[Segment]:
    """Stream one revision as segments without loading the whole table.

    Uses keyset pagination and ``fetchmany`` so at most ``segment_size``
    rows are materialized at any moment, even for 100k+ row revisions.
    """
    index = 0
    last_seq: Optional[int] = None
    while True:
        if last_seq is None:
            sql = (
                "SELECT revision, seq, id_kind, id_value, amount_kind, "
                "amount_text, amount_fen, note FROM revision_rows "
                "WHERE revision = ? ORDER BY seq LIMIT ?"
            )
            params = (revision, segment_size)
        else:
            sql = (
                "SELECT revision, seq, id_kind, id_value, amount_kind, "
                "amount_text, amount_fen, note FROM revision_rows "
                "WHERE revision = ? AND seq > ? ORDER BY seq LIMIT ?"
            )
            params = (revision, last_seq, segment_size)
        cursor = await db.execute(sql, params)
        try:
            rows = await cursor.fetchmany(segment_size)
        finally:
            await cursor.close()
        if not rows:
            break
        records = [_to_record(row) for row in rows]
        last_seq = records[-1].seq
        yield Segment(revision=revision, index=index, rows=records)
        index += 1
