"""
Durable migration ledger storage (SQLite, standard library only).

The store is the system of record for:

- canonical event identities (``source`` + ``id``);
- every actual binding observation (raw headers/body + extracted time
  evidence) with a content fingerprint for idempotent delivery;
- the append-only time-evidence timeline (original tokens and signed
  supplements);
- a transactional outbox feeding the legacy v0.3 entry;
- persisted entry mode (dual reception vs withdrawn new entry) and audit.

Connections are thread-local so concurrent ingestion threads never share
transaction state; write transactions are additionally serialized by a
process-wide lock (SQLite file locking + busy timeout provide the outer
safety).  All read paths pass through :class:`ReadMeter` so the historical
review can prove that incremental supplement reads touch at most one tenth
of the persistent bytes/rows of a full recomputation.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Sequence

from cloudevents.migration.time_evidence import (
    STATUS_PENDING,
    STATUS_PROVEN,
    STATUS_SUPPLEMENTED,
    utc_now_iso,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS entry_mode (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL,
    reason TEXT,
    updated_seq INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    event_id TEXT NOT NULL,
    specversion TEXT NOT NULL,
    event_type TEXT NOT NULL,
    canonical_json TEXT NOT NULL,
    time_status TEXT NOT NULL DEFAULT 'pending',
    business_date TEXT,
    first_seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_identity ON events(source, event_id);
CREATE INDEX IF NOT EXISTS idx_events_time_status ON events(time_status);

CREATE TABLE IF NOT EXISTS observations (
    obs_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL REFERENCES events(event_key),
    binding TEXT NOT NULL,
    mode TEXT NOT NULL,
    headers_json TEXT NOT NULL,
    body BLOB NOT NULL,
    raw_time TEXT,
    offset_minutes INTEGER,
    wire_instant TEXT,
    fingerprint TEXT NOT NULL UNIQUE,
    delivery_seq INTEGER NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_observations_event ON observations(event_key);
CREATE INDEX IF NOT EXISTS idx_observations_binding ON observations(binding);

CREATE TABLE IF NOT EXISTS time_evidence (
    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL,
    revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    raw_time TEXT,
    instant_utc TEXT,
    offset_minutes INTEGER,
    business_date TEXT,
    binding TEXT,
    issuer TEXT,
    key_id TEXT,
    signature TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    supplement_json TEXT,
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(event_key, revision)
);
CREATE INDEX IF NOT EXISTS idx_evidence_event ON time_evidence(event_key);
CREATE INDEX IF NOT EXISTS idx_evidence_status ON time_evidence(status);

CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'event',
    delivery_fp TEXT NOT NULL,
    binding TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    processed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_status_seq ON outbox(status, seq);

CREATE TABLE IF NOT EXISTS audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


@dataclass
class ReadUsage:
    rows_read: int = 0
    bytes_read: int = 0

    def add(self, rows: Sequence[sqlite3.Row]) -> None:
        for row in rows:
            self.rows_read += 1
            for value in tuple(row):
                if isinstance(value, (bytes, bytearray)):
                    self.bytes_read += len(bytes(value))
                elif value is not None:
                    self.bytes_read += len(str(value).encode("utf-8", errors="replace"))

    def ratio_to(self, other: "ReadUsage") -> float:
        if other.bytes_read == 0:
            return 0.0 if self.bytes_read == 0 else float("inf")
        return self.bytes_read / other.bytes_read


class ReadMeter:
    """Accumulates persistent read volume (rows and decoded cell bytes)."""

    def __init__(self) -> None:
        self.usage = ReadUsage()

    def count(self, rows: Sequence[sqlite3.Row]) -> None:
        self.usage.add(rows)

    def reset(self) -> None:
        self.usage = ReadUsage()

    def snapshot(self) -> ReadUsage:
        return ReadUsage(self.usage.rows_read, self.usage.bytes_read)


class MigrationStore:
    """Thread-safe SQLite-backed migration ledger store."""

    def __init__(
        self,
        path: str = ":memory:",
        meter: ReadMeter | None = None,
    ) -> None:
        self.path = path
        self.meter = meter or ReadMeter()
        self._write_lock = threading.RLock()
        self._local = threading.local()
        self._all_connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()

        main_connection = self._connect()
        main_connection.executescript(SCHEMA)
        main_connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            check_same_thread=True,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
        with self._connections_lock:
            self._all_connections.append(connection)
        return connection

    def _conn(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = self._connect()
            self._local.connection = connection
        return connection

    # ------------------------------------------------------------------
    # Transaction / read helpers
    # ------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """
        Serialized write transaction on the current thread's connection.

        The connection runs in autocommit mode; ``BEGIN IMMEDIATE`` takes
        the write lock up front so concurrent ingestion threads serialize
        cleanly instead of interleaving transaction state.
        """
        with self._write_lock:
            connection = self._conn()
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        rows = list(self._conn().execute(sql, params).fetchall())
        self.meter.count(rows)
        return rows

    def _query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._conn().execute(sql, params).fetchone()
        if row is not None:
            self.meter.count([row])
        return row

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self._conn().execute(sql, params)

    def close(self) -> None:
        with self._connections_lock:
            connections = list(self._all_connections)
            self._all_connections.clear()
        for connection in connections:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------
    # Entry mode and audit
    # ------------------------------------------------------------------

    def get_mode_row(self) -> sqlite3.Row | None:
        return self._query_one("SELECT * FROM entry_mode WHERE id = 1")

    def get_mode(self, default: str = "dual") -> str:
        row = self.get_mode_row()
        return str(row["mode"]) if row is not None else default

    def set_mode(self, mode: str, reason: str | None, seq: int = 0) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO entry_mode (id, mode, reason, updated_seq, updated_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    mode = excluded.mode,
                    reason = excluded.reason,
                    updated_seq = excluded.updated_seq,
                    updated_at = excluded.updated_at
                """,
                (mode, reason, seq, now),
            )
            conn.execute(
                "INSERT INTO audit (kind, detail_json, created_at) VALUES (?, ?, ?)",
                (
                    "entry_mode_change",
                    json.dumps({"mode": mode, "reason": reason}),
                    now,
                ),
            )

    def add_audit(self, kind: str, detail: dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO audit (kind, detail_json, created_at) VALUES (?, ?, ?)",
                (
                    kind,
                    json.dumps(detail, ensure_ascii=False, sort_keys=True),
                    utc_now_iso(),
                ),
            )

    def list_audit(self, limit: int = 100) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM audit ORDER BY audit_id DESC LIMIT ?", (limit,)
        )

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def get_event(self, event_key: str) -> sqlite3.Row | None:
        return self._query_one("SELECT * FROM events WHERE event_key = ?", (event_key,))

    def insert_event(
        self,
        *,
        event_key: str,
        source: str,
        event_id: str,
        specversion: str,
        event_type: str,
        canonical_json: str,
        time_status: str,
        business_date: str | None,
        seq: int,
        now: str | None = None,
    ) -> None:
        timestamp = now or utc_now_iso()
        self._execute(
            """
            INSERT INTO events (
                event_key, source, event_id, specversion, event_type,
                canonical_json, time_status, business_date, first_seq,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_key,
                source,
                event_id,
                specversion,
                event_type,
                canonical_json,
                time_status,
                business_date,
                seq,
                timestamp,
                timestamp,
            ),
        )

    def update_event_time(
        self,
        event_key: str,
        time_status: str,
        business_date: str | None,
        now: str | None = None,
    ) -> None:
        self._execute(
            "UPDATE events SET time_status = ?, business_date = ?, updated_at = ? "
            "WHERE event_key = ?",
            (time_status, business_date, now or utc_now_iso(), event_key),
        )

    def touch_event_canonical(self, event_key: str, canonical_json: str) -> None:
        self._execute(
            "UPDATE events SET canonical_json = ?, updated_at = ? WHERE event_key = ?",
            (canonical_json, utc_now_iso(), event_key),
        )

    def count_events(self) -> int:
        row = self._query_one("SELECT COUNT(*) AS c FROM events")
        return int(row["c"]) if row else 0

    def list_events(self) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM events ORDER BY first_seq, event_key")

    def list_event_keys_by_status(self, status: str) -> list[str]:
        rows = self._query(
            "SELECT event_key FROM events WHERE time_status = ? ORDER BY event_key",
            (status,),
        )
        return [str(row["event_key"]) for row in rows]

    # ------------------------------------------------------------------
    # Observations (actual binding deliveries)
    # ------------------------------------------------------------------

    def find_delivery(self, fingerprint: str) -> sqlite3.Row | None:
        return self._query_one(
            "SELECT * FROM observations WHERE fingerprint = ?", (fingerprint,)
        )

    def insert_observation(
        self,
        *,
        event_key: str,
        binding: str,
        mode: str,
        headers_json: str,
        body: bytes,
        raw_time: str | None,
        offset_minutes: int | None,
        wire_instant: str | None,
        fingerprint: str,
        delivery_seq: int,
        received_at: str,
    ) -> int:
        cursor = self._execute(
            """
            INSERT INTO observations (
                event_key, binding, mode, headers_json, body, raw_time,
                offset_minutes, wire_instant, fingerprint, delivery_seq, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_key,
                binding,
                mode,
                headers_json,
                body,
                raw_time,
                offset_minutes,
                wire_instant,
                fingerprint,
                delivery_seq,
                received_at,
            ),
        )
        return int(cursor.lastrowid or 0)

    def list_observations(self, event_key: str) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM observations WHERE event_key = ? ORDER BY obs_id",
            (event_key,),
        )

    def list_observation_meta(self, event_key: str) -> list[sqlite3.Row]:
        return self._query(
            """
            SELECT event_key, binding, mode, raw_time, offset_minutes, fingerprint
            FROM observations WHERE event_key = ? ORDER BY obs_id
            """,
            (event_key,),
        )

    def list_all_observation_meta(self) -> list[sqlite3.Row]:
        return self._query(
            """
            SELECT event_key, binding, mode, raw_time, offset_minutes, fingerprint
            FROM observations ORDER BY obs_id
            """
        )

    def count_observations(self) -> int:
        row = self._query_one("SELECT COUNT(*) AS c FROM observations")
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------
    # Time evidence timeline
    # ------------------------------------------------------------------

    def next_evidence_revision(self, event_key: str) -> int:
        row = self._query_one(
            "SELECT COALESCE(MAX(revision), 0) + 1 AS next_rev "
            "FROM time_evidence WHERE event_key = ?",
            (event_key,),
        )
        return int(row["next_rev"]) if row else 1

    def insert_evidence(
        self,
        *,
        event_key: str,
        revision: int,
        kind: str,
        status: str,
        raw_time: str | None,
        instant_utc: str | None,
        offset_minutes: int | None,
        business_date: str | None,
        binding: str | None,
        seq: int,
        issuer: str | None = None,
        key_id: str | None = None,
        signature: str | None = None,
        verified: bool = False,
        supplement_json: str | None = None,
        created_at: str | None = None,
    ) -> int:
        cursor = self._execute(
            """
            INSERT INTO time_evidence (
                event_key, revision, kind, status, raw_time, instant_utc,
                offset_minutes, business_date, binding, issuer, key_id,
                signature, verified, supplement_json, seq, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_key,
                revision,
                kind,
                status,
                raw_time,
                instant_utc,
                offset_minutes,
                business_date,
                binding,
                issuer,
                key_id,
                signature,
                1 if verified else 0,
                supplement_json,
                seq,
                created_at or utc_now_iso(),
            ),
        )
        return int(cursor.lastrowid or 0)

    def list_evidence(self, event_key: str) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM time_evidence WHERE event_key = ? ORDER BY revision",
            (event_key,),
        )

    def list_all_evidence(self) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM time_evidence ORDER BY evidence_id")

    def count_evidence(self) -> int:
        row = self._query_one("SELECT COUNT(*) AS c FROM time_evidence")
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------
    # Outbox (durable propagation to the legacy entry)
    # ------------------------------------------------------------------

    def insert_outbox(
        self,
        *,
        event_key: str,
        payload_json: str,
        binding: str,
        delivery_fp: str,
        kind: str = "event",
        now: str | None = None,
    ) -> int:
        cursor = self._execute(
            """
            INSERT INTO outbox (event_key, kind, delivery_fp, binding, payload_json,
                                status, created_at)
            VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (event_key, kind, delivery_fp, binding, payload_json, now or utc_now_iso()),
        )
        return int(cursor.lastrowid or 0)

    def list_pending_outbox(self, limit: int = 100000) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM outbox WHERE status IN ('PENDING', 'DISPATCHING') "
            "ORDER BY seq LIMIT ?",
            (limit,),
        )

    def mark_outbox(self, seq: int, status: str, error: str | None = None) -> None:
        with self._write_lock:
            connection = self._conn()
            if status == "PROCESSED":
                connection.execute(
                    "UPDATE outbox SET status = ?, processed_at = ?, last_error = NULL, "
                    "attempts = attempts + 1 WHERE seq = ?",
                    (status, utc_now_iso(), seq),
                )
            else:
                connection.execute(
                    "UPDATE outbox SET status = ?, last_error = ?, attempts = attempts + 1 "
                    "WHERE seq = ?",
                    (status, error, seq),
                )

    def count_outbox(self, status: str | None = None) -> int:
        if status is None:
            row = self._query_one("SELECT COUNT(*) AS c FROM outbox")
        else:
            row = self._query_one(
                "SELECT COUNT(*) AS c FROM outbox WHERE status = ?", (status,)
            )
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------
    # Snapshot / stats
    # ------------------------------------------------------------------

    def counts(self) -> dict[str, int]:
        return {
            "events": self.count_events(),
            "observations": self.count_observations(),
            "evidence": self.count_evidence(),
            "outbox_pending": self.count_outbox("PENDING"),
            "outbox_processed": self.count_outbox("PROCESSED"),
            "pending_events": len(self.list_event_keys_by_status(STATUS_PENDING)),
            "proven_events": len(self.list_event_keys_by_status(STATUS_PROVEN)),
            "supplemented_events": len(
                self.list_event_keys_by_status(STATUS_SUPPLEMENTED)
            ),
        }

    def snapshot_rows(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "events": [dict(row) for row in self.list_events()],
            "evidence": [dict(row) for row in self.list_all_evidence()],
            "observations": [
                {
                    key: value
                    for key, value in dict(row).items()
                    if key not in ("headers_json", "body")
                }
                for row in self.list_all_observation_meta()
            ],
            "outbox": [
                dict(row) for row in self._query("SELECT * FROM outbox ORDER BY seq")
            ],
            "audit": [dict(row) for row in self.list_audit(100000)],
        }
