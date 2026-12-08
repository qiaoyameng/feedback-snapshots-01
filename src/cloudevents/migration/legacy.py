"""
The legacy v0.3 entry ledger — the "old entry" side of the migration.

The new dual-reception gateway durably accepts a message first (its own
SQLite system of record and outbox), then propagates a v0.3-native
projection here.  This ledger is intentionally a separate durable store so
the crash window "new entry accepted, old entry has not seen the result" is
real: killing the process between the two writes leaves an outbox row that
recovery replays idempotently.

Already-issued v0.3 material is stored and read back through the SDK v0.3
factory, so legacy documents remain readable in their original version.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass

from cloudevents.core.base import BaseCloudEvent
from cloudevents.core.formats.json import JSONFormat
from cloudevents.migration.time_evidence import utc_now_iso


@dataclass(frozen=True)
class LegacyProjection:
    """A v0.3-native event projection delivered to the old entry."""

    event_key: str
    source: str
    event_id: str
    specversion: str
    wire_json: str
    binding: str
    fingerprint: str
    outbox_seq: int = 0

    def to_json(self) -> str:
        return json.dumps(
            {
                "event_key": self.event_key,
                "source": self.source,
                "event_id": self.event_id,
                "specversion": self.specversion,
                "wire_json": self.wire_json,
                "binding": self.binding,
                "fingerprint": self.fingerprint,
                "outbox_seq": self.outbox_seq,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, payload: str) -> "LegacyProjection":
        data = json.loads(payload)
        return cls(
            event_key=data["event_key"],
            source=data["source"],
            event_id=data["event_id"],
            specversion=data["specversion"],
            wire_json=data["wire_json"],
            binding=data["binding"],
            fingerprint=data["fingerprint"],
            outbox_seq=int(data.get("outbox_seq", 0)),
        )


class LegacyEntryLedger:
    """Durable, idempotent v0.3 ledger used as the legacy entry sink."""

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS legacy_events (
                event_key TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                event_id TEXT NOT NULL,
                specversion TEXT NOT NULL,
                wire_json TEXT NOT NULL,
                binding TEXT,
                fingerprint TEXT,
                outbox_seq INTEGER,
                applied_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_legacy_identity
                ON legacy_events(source, event_id);
            """
        )
        self._conn.commit()

    def apply(self, projection: LegacyProjection) -> str:
        """
        Apply a projection idempotently.

        Returns ``"applied"`` for a new identity and ``"duplicate"`` when the
        identity was already booked (replay after a crash between apply and
        checkpoint marking).
        """
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO legacy_events (
                    event_key, source, event_id, specversion, wire_json,
                    binding, fingerprint, outbox_seq, applied_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_key) DO NOTHING
                """,
                (
                    projection.event_key,
                    projection.source,
                    projection.event_id,
                    projection.specversion,
                    projection.wire_json,
                    projection.binding,
                    projection.fingerprint,
                    projection.outbox_seq,
                    utc_now_iso(),
                ),
            )
            self._conn.commit()
            return "applied" if cursor.rowcount == 1 else "duplicate"

    def apply_many(self, projections: list[LegacyProjection]) -> dict[str, int]:
        applied = 0
        duplicates = 0
        with self._lock:
            for projection in projections:
                cursor = self._conn.execute(
                    """
                    INSERT INTO legacy_events (
                        event_key, source, event_id, specversion, wire_json,
                        binding, fingerprint, outbox_seq, applied_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_key) DO NOTHING
                    """,
                    (
                        projection.event_key,
                        projection.source,
                        projection.event_id,
                        projection.specversion,
                        projection.wire_json,
                        projection.binding,
                        projection.fingerprint,
                        projection.outbox_seq,
                        utc_now_iso(),
                    ),
                )
                if cursor.rowcount == 1:
                    applied += 1
                else:
                    duplicates += 1
            self._conn.commit()
        return {"applied": applied, "duplicate": duplicates}

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM legacy_events"
            ).fetchone()
        return int(row["c"])

    def keys(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_key FROM legacy_events ORDER BY applied_at, event_key"
            ).fetchall()
        return [str(row["event_key"]) for row in rows]

    def get_wire_json(self, event_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT wire_json FROM legacy_events WHERE event_key = ?",
                (event_key,),
            ).fetchone()
        return str(row["wire_json"]) if row else None

    def get_row(self, event_key: str) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(
                "SELECT * FROM legacy_events WHERE event_key = ?", (event_key,)
            ).fetchone()
        return row

    def read_event(self, event_key: str) -> BaseCloudEvent:
        """
        Read a booked legacy document through the SDK with original version
        detection (v0.3 factory).  Raises if the key is unknown.
        """
        wire_json = self.get_wire_json(event_key)
        if wire_json is None:
            raise KeyError(f"Legacy ledger has no event for {event_key!r}")
        return JSONFormat().read(None, wire_json.encode("utf-8"))

    def all_wire_json(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT wire_json FROM legacy_events ORDER BY applied_at, event_key"
            ).fetchall()
        return [str(row["wire_json"]) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
