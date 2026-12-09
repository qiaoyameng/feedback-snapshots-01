"""Durable SQLite evidence store for the fact table.

Every batch is committed in a single transaction that writes the confirmed
facts, the delivery receipts, the lineage transitions and the per-watcher
confirmed checkpoint together.  A crash therefore leaves either the whole
batch visible or none of it: the checkpoint never advances past facts that
were not durably committed.

The separate ``stream_heads`` table records the stream position observed from
empty batches (``postBatchResumeToken``).  That position is diagnostics only
and is never used as the resume checkpoint.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lineages (
    lineage_id TEXT PRIMARY KEY,
    root_db TEXT,
    root_coll TEXT,
    display_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_seq INTEGER,
    created_token TEXT,
    created_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS generations (
    generation_id TEXT PRIMARY KEY,
    lineage_id TEXT NOT NULL REFERENCES lineages(lineage_id),
    gen_index INTEGER NOT NULL,
    db TEXT NOT NULL,
    coll TEXT NOT NULL,
    born_via TEXT NOT NULL,
    born_seq INTEGER,
    born_token TEXT,
    ended_reason TEXT,
    ended_seq INTEGER,
    ended_token TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(lineage_id, gen_index)
);

CREATE INDEX IF NOT EXISTS idx_generations_ns
    ON generations(db, coll, born_seq);

CREATE TABLE IF NOT EXISTS watchers (
    watcher_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'stream',
    db TEXT,
    coll TEXT,
    lineage_id TEXT,
    generation_id TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    credential_state TEXT NOT NULL DEFAULT 'valid',
    last_event_seq INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transitions (
    transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    lineage_id TEXT,
    generation_id TEXT,
    watcher_id TEXT,
    old_db TEXT,
    old_coll TEXT,
    new_db TEXT,
    new_coll TEXT,
    seq INTEGER,
    token TEXT,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_transitions_ns
    ON transitions(old_db, old_coll, seq);

CREATE TABLE IF NOT EXISTS credential_ranges (
    range_id INTEGER PRIMARY KEY AUTOINCREMENT,
    watcher_id TEXT,
    lineage_id TEXT,
    generation_id TEXT,
    db TEXT,
    coll TEXT,
    reason TEXT NOT NULL,
    from_seq INTEGER,
    to_seq INTEGER,
    token TEXT,
    resolved_by TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS observed_events (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    watcher_id TEXT,
    origin_key TEXT,
    fact_key TEXT,
    kind TEXT,
    db TEXT,
    coll TEXT,
    to_db TEXT,
    to_coll TEXT,
    seq INTEGER,
    token TEXT,
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_observed_origin
    ON observed_events(origin_key);

CREATE TABLE IF NOT EXISTS facts (
    fact_key TEXT PRIMARY KEY,
    lineage_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    origin_key TEXT NOT NULL,
    origin_id TEXT,
    kind TEXT NOT NULL,
    db TEXT,
    coll TEXT,
    document_key TEXT,
    payload_json TEXT NOT NULL,
    raw_json TEXT,
    first_watcher TEXT,
    first_seq INTEGER,
    first_token TEXT,
    confirmed_at TEXT NOT NULL,
    delivery_count INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_facts_lineage_generation
    ON facts(lineage_id, generation_id);
CREATE INDEX IF NOT EXISTS idx_facts_ns ON facts(db, coll);
CREATE UNIQUE INDEX IF NOT EXISTS uq_facts_generation_origin
    ON facts(generation_id, origin_key);

CREATE TABLE IF NOT EXISTS fact_deliveries (
    fact_key TEXT NOT NULL REFERENCES facts(fact_key),
    watcher_id TEXT NOT NULL,
    position_seq INTEGER,
    token TEXT,
    delivered_at TEXT NOT NULL,
    PRIMARY KEY (fact_key, watcher_id, position_seq)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS checkpoints (
    watcher_id TEXT PRIMARY KEY,
    confirmed_seq INTEGER,
    confirmed_token TEXT,
    last_fact_key TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stream_heads (
    watcher_id TEXT PRIMARY KEY,
    head_seq INTEGER,
    head_token TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    watcher_id TEXT,
    received INTEGER NOT NULL,
    confirmed INTEGER NOT NULL,
    duplicates INTEGER NOT NULL,
    control INTEGER NOT NULL,
    committed_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def dumps_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


class DurableStore:
    """SQLite-backed evidence store with one shared connection.

    The connection is created with ``check_same_thread=False``; callers serialize
    access through :attr:`lock` (the :class:`~fact_table.ledger.FactTable`
    engine holds its own re-entrant lock around every public operation).
    """

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self.lock = threading.RLock()
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(
            path,
            check_same_thread=False,
            isolation_level=None,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        # NORMAL is durable across process exit (the crash model here); FULL
        # only adds power-loss fsyncs that dominate batch commit latency.
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.executescript(_SCHEMA)
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )

    def begin(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        try:
            self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Explicit write transaction (the connection runs in autocommit mode)."""
        self.begin()
        try:
            yield self.conn
            self.commit()
        except BaseException:
            self.rollback()
            raise

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            cursor = self.conn.execute(sql, tuple(params))
            return list(cursor.fetchall())

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, tuple(params))

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def __enter__(self) -> DurableStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None
