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

"""Durable SQLite-backed storage for inventory recovery.

The store is append-first: inbound proofs land in an immutable event log with
a per-event durable receipt.  Materialised inventory rows live in a separate
ledger that recovery rewrites one approved scope at a time.  Published
snapshots are kept in their own tables so a pre-recovery published result can
always be re-opened from its original receipt.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping, Sequence

from .model import IOCounter, LedgerRow

SCHEMA = """
CREATE TABLE IF NOT EXISTS authorizations (
    source TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    category TEXT NOT NULL,
    PRIMARY KEY (source, warehouse, category)
);

CREATE TABLE IF NOT EXISTS event_log (
    event_id TEXT PRIMARY KEY,
    receipt_hash TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    event_type TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    category TEXT NOT NULL,
    seq INTEGER NOT NULL,
    mode TEXT NOT NULL,
    authorized INTEGER NOT NULL,
    payload TEXT NOT NULL,
    headers TEXT NOT NULL,
    body BLOB NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_event_log_scope
    ON event_log (warehouse, category, event_type, seq);

CREATE TABLE IF NOT EXISTS receipts (
    event_id TEXT PRIMARY KEY,
    receipt_hash TEXT NOT NULL,
    event_type TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    category TEXT NOT NULL,
    seq INTEGER NOT NULL,
    mode TEXT NOT NULL,
    duplicated INTEGER NOT NULL DEFAULT 0,
    authorized INTEGER NOT NULL DEFAULT 1,
    superseded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scope_state (
    warehouse TEXT NOT NULL,
    category TEXT NOT NULL,
    manifest_event_id TEXT,
    manifest_seq INTEGER,
    page_count INTEGER,
    complete INTEGER NOT NULL DEFAULT 0,
    authorized INTEGER NOT NULL DEFAULT 0,
    last_basis TEXT,
    last_seq INTEGER NOT NULL DEFAULT -1,
    last_event_id TEXT,
    PRIMARY KEY (warehouse, category)
);

CREATE TABLE IF NOT EXISTS ledger (
    warehouse TEXT NOT NULL,
    category TEXT NOT NULL,
    sku TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    basis TEXT NOT NULL,
    last_event_id TEXT NOT NULL,
    last_sequence INTEGER NOT NULL,
    PRIMARY KEY (warehouse, category, sku)
);
CREATE INDEX IF NOT EXISTS ix_ledger_scope
    ON ledger (warehouse, category);

CREATE TABLE IF NOT EXISTS applied_deltas (
    warehouse TEXT NOT NULL,
    category TEXT NOT NULL,
    event_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (warehouse, category, event_id)
);

CREATE TABLE IF NOT EXISTS snapshots (
    receipt_hash TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    created_at TEXT NOT NULL,
    scope_count INTEGER NOT NULL,
    row_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshot_rows (
    receipt_hash TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    category TEXT NOT NULL,
    sku TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    basis TEXT NOT NULL,
    last_event_id TEXT NOT NULL,
    last_sequence INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_snapshot_rows
    ON snapshot_rows (receipt_hash);
"""


class Store:
    """Thin, instrumented SQLite wrapper used by the recovery engine."""

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.io = IOCounter()
        self._crash_hook: Any = None
        self._armed: set[str] = set()

    def close(self) -> None:
        self.conn.close()

    def install_crash_hook(self, hook: Any, checkpoints: Sequence[str]) -> None:
        """Register ``hook(checkpoint)`` to fire at named durability points."""
        self._crash_hook = hook
        self._armed = set(checkpoints)

    def fire_checkpoint(self, name: str) -> None:
        if self._crash_hook is not None and name in self._armed:
            self._armed.discard(name)
            self._crash_hook(name)

    def reset_io(self) -> None:
        self.io.reset()

    def io_snapshot(self) -> IOCounter:
        return IOCounter(
            rows_read=self.io.rows_read,
            rows_written=self.io.rows_written,
            statements=self.io.statements,
            sqlite_changes=self.io.sqlite_changes,
        )

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        cursor = self.conn.execute(sql, params)
        self.io.statements += 1
        return cursor

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        cursor = self.execute(sql, params)
        row = cursor.fetchone()
        self.io.rows_read += 1 if row is not None else 0
        return row

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        cursor = self.execute(sql, params)
        rows = cursor.fetchall()
        self.io.rows_read += len(rows)
        return rows

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Commit-scoped transaction that attributes durable writes to I/O."""
        before = self.conn.total_changes
        try:
            yield self.conn
        except BaseException:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()
            self.io.sqlite_changes += self.conn.total_changes - before
            self.io.rows_written += self.conn.total_changes - before

    # -- authorization -----------------------------------------------------

    def grant(self, source: str, warehouse: str, category: str) -> None:
        with self.transaction():
            self.execute(
                "INSERT OR IGNORE INTO authorizations "
                "(source, warehouse, category) VALUES (?, ?, ?)",
                (source, warehouse, category),
            )

    def is_authorized(self, source: str, warehouse: str, category: str) -> bool:
        row = self.fetchone(
            "SELECT 1 FROM authorizations WHERE source = ? AND ("
            "warehouse = ? OR warehouse = '*') AND "
            "(category = ? OR category = '*') LIMIT 1",
            (source, warehouse, category),
        )
        return row is not None

    def list_grants(self) -> list[tuple[str, str, str]]:
        return [
            (row["source"], row["warehouse"], row["category"])
            for row in self.fetchall(
                "SELECT source, warehouse, category FROM authorizations "
                "ORDER BY source, warehouse, category"
            )
        ]

    # -- event log ---------------------------------------------------------

    def has_event(self, event_id: str) -> sqlite3.Row | None:
        return self.fetchone(
            "SELECT * FROM event_log WHERE event_id = ?", (event_id,)
        )

    def append_event(self, received: Any, authorized: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.execute(
            "INSERT INTO event_log (event_id, receipt_hash, source, event_type, "
            "warehouse, category, seq, mode, authorized, payload, headers, body, "
            "received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                received.event_id,
                received.receipt_hash,
                received.source,
                received.event_type.value,
                received.scope.warehouse,
                received.scope.category,
                received.sequence,
                received.mode.value,
                1 if authorized else 0,
                json.dumps(received.data, sort_keys=True),
                json.dumps(received.raw_headers, sort_keys=True),
                received.raw_body,
                now,
            ),
        )

    def scope_events(
        self, warehouse: str, category: str
    ) -> dict[str, list[sqlite3.Row]]:
        sql = (
            "SELECT *, rowid AS rid FROM event_log WHERE warehouse = ? "
            "AND category = ? AND event_type = ? ORDER BY seq ASC, rowid ASC"
        )
        return {
            event_type: self.fetchall(sql, (warehouse, category, event_type))
            for event_type in (
                "com.example.inventory.manifest.v1",
                "com.example.inventory.page.v1",
                "com.example.inventory.delta.v1",
            )
        }

    def known_scopes(self) -> list[tuple[str, str]]:
        return [
            (row["warehouse"], row["category"])
            for row in self.fetchall(
                "SELECT DISTINCT warehouse, category FROM event_log "
                "ORDER BY warehouse, category"
            )
        ]

    # -- receipts ----------------------------------------------------------

    def insert_receipt(self, receipt: Any) -> None:
        self.execute(
            "INSERT INTO receipts (event_id, receipt_hash, event_type, warehouse, "
            "category, seq, mode, duplicated, authorized, superseded, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                receipt.event_id,
                receipt.receipt_hash,
                receipt.event_type,
                receipt.warehouse,
                receipt.category,
                receipt.sequence,
                receipt.mode,
                1 if receipt.duplicated else 0,
                1 if receipt.authorized else 0,
                1 if receipt.superseded else 0,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    def get_receipt(self, event_id: str) -> sqlite3.Row | None:
        return self.fetchone("SELECT * FROM receipts WHERE event_id = ?", (event_id,))

    # -- scope state -------------------------------------------------------

    def get_scope_state(self, warehouse: str, category: str) -> sqlite3.Row | None:
        return self.fetchone(
            "SELECT * FROM scope_state WHERE warehouse = ? AND category = ?",
            (warehouse, category),
        )

    def upsert_scope_state(self, state: Mapping[str, Any]) -> None:
        self.execute(
            "INSERT INTO scope_state (warehouse, category, manifest_event_id, "
            "manifest_seq, page_count, complete, authorized, last_basis, "
            "last_seq, last_event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(warehouse, category) DO UPDATE SET "
            "manifest_event_id = excluded.manifest_event_id, "
            "manifest_seq = excluded.manifest_seq, "
            "page_count = excluded.page_count, "
            "complete = excluded.complete, "
            "authorized = excluded.authorized, "
            "last_basis = excluded.last_basis, "
            "last_seq = excluded.last_seq, "
            "last_event_id = excluded.last_event_id",
            (
                state["warehouse"],
                state["category"],
                state.get("manifest_event_id"),
                state.get("manifest_seq"),
                state.get("page_count"),
                1 if state.get("complete") else 0,
                1 if state.get("authorized") else 0,
                state.get("last_basis"),
                state.get("last_seq", -1),
                state.get("last_event_id"),
            ),
        )

    # -- ledger ------------------------------------------------------------

    def delete_scope_ledger(self, warehouse: str, category: str) -> None:
        self.execute(
            "DELETE FROM ledger WHERE warehouse = ? AND category = ?",
            (warehouse, category),
        )

    def insert_ledger_row(self, row: LedgerRow) -> None:
        self.execute(
            "INSERT INTO ledger (warehouse, category, sku, quantity, basis, "
            "last_event_id, last_sequence) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row.warehouse,
                row.category,
                row.sku,
                row.quantity,
                row.basis,
                row.last_event_id,
                row.last_sequence,
            ),
        )

    def scope_ledger(self, warehouse: str, category: str) -> list[LedgerRow]:
        rows = self.fetchall(
            "SELECT * FROM ledger WHERE warehouse = ? AND category = ? "
            "ORDER BY sku",
            (warehouse, category),
        )
        return [
            LedgerRow(
                warehouse=row["warehouse"],
                category=row["category"],
                sku=row["sku"],
                quantity=row["quantity"],
                basis=row["basis"],
                last_event_id=row["last_event_id"],
                last_sequence=row["last_sequence"],
            )
            for row in rows
        ]

    def all_ledger(self) -> list[LedgerRow]:
        rows = self.fetchall(
            "SELECT * FROM ledger ORDER BY warehouse, category, sku"
        )
        return [
            LedgerRow(
                warehouse=row["warehouse"],
                category=row["category"],
                sku=row["sku"],
                quantity=row["quantity"],
                basis=row["basis"],
                last_event_id=row["last_event_id"],
                last_sequence=row["last_sequence"],
            )
            for row in rows
        ]

    # -- applied deltas ----------------------------------------------------

    def delta_applied(self, warehouse: str, category: str, event_id: str) -> bool:
        return (
            self.fetchone(
                "SELECT 1 FROM applied_deltas WHERE warehouse = ? AND category = ? "
                "AND event_id = ?",
                (warehouse, category, event_id),
            )
            is not None
        )

    def record_delta(
        self, warehouse: str, category: str, event_id: str, seq: int
    ) -> None:
        self.execute(
            "INSERT OR IGNORE INTO applied_deltas "
            "(warehouse, category, event_id, seq) VALUES (?, ?, ?, ?)",
            (warehouse, category, event_id, seq),
        )

    def clear_scope_deltas(self, warehouse: str, category: str) -> None:
        self.execute(
            "DELETE FROM applied_deltas WHERE warehouse = ? AND category = ?",
            (warehouse, category),
        )

    # -- snapshots ---------------------------------------------------------

    def insert_snapshot(
        self, receipt_hash: str, label: str, scope_count: int, rows: list[LedgerRow]
    ) -> None:
        created_at = datetime.now(timezone.utc).isoformat()
        self.execute(
            "INSERT OR IGNORE INTO snapshots (receipt_hash, label, created_at, "
            "scope_count, row_count) VALUES (?, ?, ?, ?, ?)",
            (receipt_hash, label, created_at, scope_count, len(rows)),
        )
        existing = self.fetchone(
            "SELECT 1 FROM snapshot_rows WHERE receipt_hash = ? LIMIT 1",
            (receipt_hash,),
        )
        if existing is not None:
            return
        self.executemany(
            "INSERT INTO snapshot_rows (receipt_hash, warehouse, category, sku, "
            "quantity, basis, last_event_id, last_sequence) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    receipt_hash,
                    row.warehouse,
                    row.category,
                    row.sku,
                    row.quantity,
                    row.basis,
                    row.last_event_id,
                    row.last_sequence,
                )
                for row in rows
            ],
        )

    def executemany(self, sql: str, params: Sequence[Sequence[Any]]) -> None:
        self.conn.executemany(sql, params)
        self.io.statements += 1

    def get_snapshot(self, receipt_hash: str) -> sqlite3.Row | None:
        return self.fetchone(
            "SELECT * FROM snapshots WHERE receipt_hash = ?", (receipt_hash,)
        )

    def snapshot_rows(self, receipt_hash: str) -> list[LedgerRow]:
        rows = self.fetchall(
            "SELECT * FROM snapshot_rows WHERE receipt_hash = ? "
            "ORDER BY warehouse, category, sku",
            (receipt_hash,),
        )
        return [
            LedgerRow(
                warehouse=row["warehouse"],
                category=row["category"],
                sku=row["sku"],
                quantity=row["quantity"],
                basis=row["basis"],
                last_event_id=row["last_event_id"],
                last_sequence=row["last_sequence"],
            )
            for row in rows
        ]
