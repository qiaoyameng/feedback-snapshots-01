"""Persistent state for the consumer-recovery diagnostic.

Tables:

``acceptances`` / ``rejections``
    Durable outcomes of applying a topic position.  ``acceptances`` is the
    authority for recovery, keyed by ``(partition, offset)`` and carrying the
    assignment generation that committed it.  ``rejections`` records positions
    that were deliberately not applied (unauthorized corrections).

``business``
    The resulting business state per identity.  It shows that the authorized
    correction replaced the earlier revision while the forged one never did.

``positions``
    The *recovery* progress ledger: highest contiguous settled offset per
    partition plus the reasons a hole is still outstanding.

``max_ledger``
    The buggy legacy ledger: only the maximum acknowledged offset per partition.

``fence_events``
    Delayed acknowledgements that arrived after their assignment generation was
    superseded, and were refused.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS acceptances (
    partition INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    bizkey TEXT NOT NULL,
    revision INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    basedon TEXT,
    digest TEXT NOT NULL,
    accepted_at REAL NOT NULL,
    PRIMARY KEY (partition, offset)
);

CREATE TABLE IF NOT EXISTS rejections (
    partition INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    bizkey TEXT NOT NULL,
    reason TEXT NOT NULL,
    rejected_at REAL NOT NULL,
    PRIMARY KEY (partition, offset)
);

CREATE TABLE IF NOT EXISTS business (
    bizkey TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    basedon TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    partition INTEGER PRIMARY KEY,
    generation INTEGER NOT NULL,
    contiguous INTEGER NOT NULL DEFAULT -1,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS gaps (
    partition INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (partition, offset)
);

CREATE TABLE IF NOT EXISTS max_ledger (
    partition INTEGER PRIMARY KEY,
    max_offset INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS fence_events (
    partition INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    worker TEXT NOT NULL,
    current_generation INTEGER NOT NULL,
    observed_at REAL NOT NULL
);
"""


def open_store(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(CREATE_SQL)
    conn.commit()
    return conn
