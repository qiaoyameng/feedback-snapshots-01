#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Durable local CloudEvents inbox with per-source consumption receipts."""

from __future__ import annotations

import hashlib
import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from cloudevents.core.base import BaseCloudEvent
from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v1.event import CloudEvent
from cloudevents.settlement.model import Receipt

_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_events (
    event_id     TEXT NOT NULL PRIMARY KEY,
    source       TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    business_day TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    event_hash   TEXT NOT NULL,
    raw_event    BLOB NOT NULL,
    received_at  TEXT NOT NULL,
    acked        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS inbox_events_lookup
    ON inbox_events(business_day, source, seq);
CREATE INDEX IF NOT EXISTS inbox_events_source_seq
    ON inbox_events(source, seq);
CREATE TABLE IF NOT EXISTS inbox_receipts (
    business_day    TEXT NOT NULL,
    source          TEXT NOT NULL,
    high_watermark  INTEGER NOT NULL,
    acked_count     INTEGER NOT NULL,
    last_event_id   TEXT,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (business_day, source)
);
"""


@dataclass(frozen=True)
class InboxRecord:
    """One persisted inbox entry together with its parsed CloudEvent."""

    event_id: str
    source: str
    seq: int
    business_day: str
    event_type: str
    event_hash: str
    received_at: str
    acked: bool
    event: BaseCloudEvent

    @property
    def data(self) -> Mapping[str, Any]:
        payload = self.event.get_data()
        if not isinstance(payload, Mapping):
            raise ValueError(f"event {self.event_id} must carry a JSON object payload")
        return payload


class EventInbox:
    """Append-only local store of real CloudEvents and source receipts.

    Every event is serialized with the CloudEvents SDK before persistence and
    parsed back through the SDK on read, so downstream code always handles real
    ``CloudEvent`` instances. Writes and acknowledgements are committed with
    full synchronization, which makes the inbox safe to reopen after a crash.
    """

    def __init__(
        self,
        path: str | Path,
        clock: Callable[[], datetime] | None = None,
        ack_gate: Callable[[InboxRecord], bool] | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._ack_gate = ack_gate
        self._format = JSONFormat()
        self._connection = sqlite3.connect(str(self.path), isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        self._connection.execute("PRAGMA busy_timeout=10000")
        self._connection.executescript(_SCHEMA)
        self._reads = 0

    def set_ack_gate(self, ack_gate: Callable[[InboxRecord], bool] | None) -> None:
        """Install a gate simulating delayed consumption receipts.

        The gate receives a record about to be acknowledged; returning ``False``
        holds the acknowledgement back until a later retry.
        """
        self._ack_gate = ack_gate

    @property
    def reads(self) -> int:
        """Number of events handed to consumers since the counter was reset."""
        return self._reads

    def reset_read_counter(self) -> None:
        self._reads = 0

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "EventInbox":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _serialize(self, event: BaseCloudEvent) -> bytes:
        return bytes(self._format.write(event))

    def _parse(self, raw: bytes) -> BaseCloudEvent:
        return self._format.read(CloudEvent, raw)

    @staticmethod
    def hash_event(raw_event: bytes) -> str:
        return hashlib.sha256(raw_event).hexdigest()

    def ingest(self, event: BaseCloudEvent) -> tuple[InboxRecord, bool]:
        """Persist one CloudEvent.

        Redelivery of the same ``event_id`` or ``(source, seq)`` pair is
        idempotent: the previously stored record is returned unchanged.

        :return: ``(record, created)`` where ``created`` is ``False`` when the
            event was already present.
        """
        subject = event.get_subject()
        if not subject:
            raise ValueError("settlement events must set the 'subject' business day")
        payload = event.get_data()
        if not isinstance(payload, Mapping) or "seq" not in payload:
            raise ValueError(
                f"event {event.get_id()} payload must contain a 'seq' field"
            )
        raw = self._serialize(event)
        existing = self._connection.execute(
            "SELECT event_id FROM inbox_events WHERE event_id = ? OR "
            "(source = ? AND seq = ?)",
            (event.get_id(), event.get_source(), int(payload["seq"])),
        ).fetchone()
        if existing is not None:
            return self._load(event.get_id()), False

        record = (
            event.get_id(),
            event.get_source(),
            int(payload["seq"]),
            subject,
            event.get_type(),
            self.hash_event(raw),
            raw,
            self._clock().isoformat(),
        )
        self._connection.execute(
            "INSERT INTO inbox_events (event_id, source, seq, business_day, "
            "event_type, event_hash, raw_event, received_at, acked) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
            record,
        )
        return self._load(event.get_id()), True

    def ingest_many(
        self, events: Iterator[BaseCloudEvent] | list[BaseCloudEvent]
    ) -> int:
        """Ingest a batch, returning the number of newly stored events."""
        created = 0
        for event in events:
            _, was_created = self.ingest(event)
            if was_created:
                created += 1
        return created

    def _load(self, event_id: str) -> InboxRecord:
        row = self._connection.execute(
            "SELECT * FROM inbox_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown event {event_id}")
        return self._to_record(row)

    def _to_record(self, row: sqlite3.Row) -> InboxRecord:
        return InboxRecord(
            event_id=row["event_id"],
            source=row["source"],
            seq=row["seq"],
            business_day=row["business_day"],
            event_type=row["event_type"],
            event_hash=row["event_hash"],
            received_at=row["received_at"],
            acked=bool(row["acked"]),
            event=self._parse(row["raw_event"]),
        )

    def stream(
        self,
        business_day: str,
        source: str | None = None,
        seq_from: int | None = None,
        seq_to: int | None = None,
        include_acked: bool = True,
        count_reads: bool = True,
    ) -> Iterator[InboxRecord]:
        """Yield inbox records in deterministic ``(source, seq)`` order."""
        clauses = ["business_day = ?"]
        params: list[Any] = [business_day]
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if seq_from is not None:
            clauses.append("seq >= ?")
            params.append(seq_from)
        if seq_to is not None:
            clauses.append("seq <= ?")
            params.append(seq_to)
        if not include_acked:
            clauses.append("acked = 0")
        query = (
            "SELECT * FROM inbox_events WHERE "
            + " AND ".join(clauses)
            + " ORDER BY source, seq"
        )
        for row in self._connection.execute(query, params):
            if count_reads:
                self._reads += 1
            yield self._to_record(row)

    def event_hashes(self, business_day: str) -> dict[str, str]:
        """Return ``event_id -> event_hash`` without parsing CloudEvents."""
        rows = self._connection.execute(
            "SELECT event_id, event_hash FROM inbox_events WHERE business_day = ?",
            (business_day,),
        ).fetchall()
        return {row["event_id"]: row["event_hash"] for row in rows}

    def ingest_batch(self, events: Sequence[BaseCloudEvent]) -> int:
        """Persist a batch of events in one transaction.

        Duplicate ``event_id`` values are ignored idempotently. Returns the
        number of newly stored events.
        """
        rows: list[tuple[Any, ...]] = []
        for event in events:
            subject = event.get_subject()
            if not subject:
                raise ValueError(
                    "settlement events must set the 'subject' business day"
                )
            payload = event.get_data()
            if not isinstance(payload, Mapping) or "seq" not in payload:
                raise ValueError(
                    f"event {event.get_id()} payload must contain a 'seq' field"
                )
            raw = self._serialize(event)
            rows.append(
                (
                    event.get_id(),
                    event.get_source(),
                    int(payload["seq"]),
                    subject,
                    event.get_type(),
                    self.hash_event(raw),
                    raw,
                    self._clock().isoformat(),
                )
            )
        before = self.total_events()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            self._connection.executemany(
                "INSERT OR IGNORE INTO inbox_events (event_id, source, seq, "
                "business_day, event_type, event_hash, raw_event, received_at, "
                "acked) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                rows,
            )
            self._connection.execute("COMMIT")
        except Exception:
            self._connection.execute("ROLLBACK")
            raise
        return self.total_events() - before

    def ack(self, record: InboxRecord) -> Receipt | None:
        """Acknowledge one consumed event and advance its source receipt.

        Returns the updated receipt, or ``None`` when an installed ack gate
        withholds the acknowledgement to simulate a delayed receipt.
        """
        if self._ack_gate is not None and not self._ack_gate(record):
            return None
        self.ack_batch([record])
        receipt = self.get_receipt(record.business_day, record.source)
        assert receipt is not None
        return receipt

    def ack_batch(self, records: Sequence[InboxRecord]) -> int:
        """Acknowledge many records in a single durable transaction.

        Records withheld by the ack gate are skipped and stay unacked for a
        later retry. Returns the number of newly acknowledged records.
        """
        allowed = [
            record
            for record in records
            if self._ack_gate is None or self._ack_gate(record)
        ]
        if not allowed:
            return 0
        timestamp = self._clock().isoformat()
        grouped: dict[tuple[str, str], list[InboxRecord]] = defaultdict(list)
        for record in allowed:
            grouped[(record.business_day, record.source)].append(record)

        newly_acked_total = 0
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            for (business_day, source), group in grouped.items():
                ids = [record.event_id for record in group]
                placeholders = ",".join("?" for _ in ids)
                rows = self._connection.execute(
                    f"SELECT event_id, seq FROM inbox_events "
                    f"WHERE event_id IN ({placeholders}) AND acked = 0",
                    ids,
                ).fetchall()
                if not rows:
                    continue
                newly_acked_total += len(rows)
                self._connection.executemany(
                    "UPDATE inbox_events SET acked = 1 WHERE event_id = ?",
                    [(row["event_id"],) for row in rows],
                )
                max_seq = max(int(row["seq"]) for row in rows)
                last_id = max(rows, key=lambda row: int(row["seq"]))["event_id"]
                self._connection.execute(
                    "INSERT INTO inbox_receipts (business_day, source, "
                    "high_watermark, acked_count, last_event_id, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(business_day, source) DO UPDATE SET "
                    "high_watermark = MAX(inbox_receipts.high_watermark, "
                    "excluded.high_watermark), "
                    "acked_count = inbox_receipts.acked_count + excluded.acked_count, "
                    "last_event_id = excluded.last_event_id, "
                    "updated_at = excluded.updated_at",
                    (
                        business_day,
                        source,
                        max_seq,
                        len(rows),
                        last_id,
                        timestamp,
                    ),
                )
            self._connection.execute("COMMIT")
        except Exception:
            self._connection.execute("ROLLBACK")
            raise
        return newly_acked_total

    def get_receipt(self, business_day: str, source: str) -> Receipt | None:
        row = self._connection.execute(
            "SELECT * FROM inbox_receipts WHERE business_day = ? AND source = ?",
            (business_day, source),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_receipt(row)

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> Receipt:
        return Receipt(
            source=row["source"],
            high_watermark=row["high_watermark"],
            acked_count=row["acked_count"],
            last_event_id=row["last_event_id"],
            updated_at=row["updated_at"],
        )

    def unacked_sources(self, business_day: str) -> dict[str, int]:
        """Return ``source -> unacked event count`` for one business day."""
        rows = self._connection.execute(
            "SELECT source, COUNT(*) AS n FROM inbox_events "
            "WHERE business_day = ? AND acked = 0 GROUP BY source",
            (business_day,),
        ).fetchall()
        return {row["source"]: int(row["n"]) for row in rows}

    def all_receipts(self, business_day: str | None = None) -> dict[str, Receipt]:
        if business_day is None:
            rows = self._connection.execute(
                "SELECT * FROM inbox_receipts ORDER BY business_day, source"
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM inbox_receipts WHERE business_day = ? ORDER BY source",
                (business_day,),
            ).fetchall()
        return {row["source"]: self._row_to_receipt(row) for row in rows}

    def total_events(self, business_day: str | None = None) -> int:
        if business_day is None:
            row = self._connection.execute(
                "SELECT COUNT(*) AS n FROM inbox_events"
            ).fetchone()
        else:
            row = self._connection.execute(
                "SELECT COUNT(*) AS n FROM inbox_events WHERE business_day = ?",
                (business_day,),
            ).fetchone()
        return int(row["n"])
