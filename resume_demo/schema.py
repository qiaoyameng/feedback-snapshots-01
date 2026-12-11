"""SQLite 持久化结构：所有接续判断都基于只追加事件与落库台账。"""

from __future__ import annotations

import aiosqlite

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS items (
        item_id   TEXT PRIMARY KEY,
        region    TEXT NOT NULL,
        qty       INTEGER NOT NULL,
        version   INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS item_events (
        event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id   TEXT NOT NULL,
        region    TEXT NOT NULL,
        qty       INTEGER NOT NULL,
        event_kind TEXT NOT NULL CHECK (event_kind IN ('UPSERT', 'WITHDRAW'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snapshot_facts (
        item_id     TEXT NOT NULL,
        region      TEXT NOT NULL,
        qty         INTEGER NOT NULL,
        source_event_seq INTEGER NOT NULL,
        published_run TEXT NOT NULL,
        carry_status TEXT NOT NULL
            CHECK (carry_status IN ('PUBLISHED', 'SUPERSEDED')),
        superseded_by_event INTEGER,
        PRIMARY KEY (item_id, source_event_seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS region_watermark (
        region           TEXT PRIMARY KEY,
        last_event_seq   INTEGER NOT NULL,
        updated_run      TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS delivery_receipt (
        receipt_no   TEXT PRIMARY KEY,
        item_id      TEXT NOT NULL,
        region       TEXT NOT NULL,
        qty          INTEGER NOT NULL,
        fact_event_seq INTEGER NOT NULL,
        run_id       TEXT NOT NULL,
        status       TEXT NOT NULL CHECK (status IN ('PENDING', 'ACKED')),
        created_at   TEXT NOT NULL DEFAULT (datetime('now')),
        acked_at     TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_run (
        run_id           TEXT PRIMARY KEY,
        kind             TEXT NOT NULL CHECK (kind IN ('BASE', 'CONTINUATION')),
        parent_run       TEXT,
        readable         INTEGER NOT NULL,
        note             TEXT NOT NULL DEFAULT '',
        created_at       TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_line (
        run_id        TEXT NOT NULL REFERENCES report_run(run_id),
        item_id       TEXT NOT NULL,
        region        TEXT NOT NULL,
        qty           INTEGER NOT NULL,
        fact_event_seq INTEGER NOT NULL,
        line_kind     TEXT NOT NULL
            CHECK (line_kind IN ('CARRIED', 'FRESH', 'CORRECTION')),
        active        INTEGER NOT NULL DEFAULT 1,
        receipt_no    TEXT,
        PRIMARY KEY (run_id, item_id, fact_event_seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS region_totals (
        run_id     TEXT NOT NULL REFERENCES report_run(run_id),
        region     TEXT NOT NULL,
        total_qty  INTEGER NOT NULL,
        PRIMARY KEY (run_id, region)
    )
    """,
)


async def init_schema(db: aiosqlite.Connection) -> None:
    for statement in SCHEMA_STATEMENTS:
        await db.execute(statement)
    await db.commit()
