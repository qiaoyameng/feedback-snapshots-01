"""A local stand-in for a Kafka topic, its consumer assignment and its fence.

Messages are stored as the exact bytes produced by the CloudEvents Kafka
binding.  Fetching a message constructs a :class:`KafkaMessage` and decodes it
with :func:`from_kafka_event`, so the diagnostic exercises the SDK on both the
write and the read path rather than a private serialization.

The topic also models consumer assignment generations.  Progress advances are
fenced: a worker may only move a partition forward while its generation is the
current one.  A delayed acknowledgement from a previous generation is
therefore visible as a rejected write instead of silent progress.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from cloudevents.core.bindings.kafka import KafkaMessage, from_kafka_event
from cloudevents.core.v1.event import CloudEvent

TOPIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    partition INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    key BLOB,
    value BLOB NOT NULL,
    headers TEXT NOT NULL,
    PRIMARY KEY (partition, offset)
);
CREATE TABLE IF NOT EXISTS assignments (
    partition INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    worker TEXT NOT NULL,
    assigned_at REAL NOT NULL,
    PRIMARY KEY (partition, generation)
);
"""


class FencedError(RuntimeError):
    """A worker tried to advance a partition after losing the assignment."""


class ReadMeter:
    """Counts messages actually fetched from the topic."""

    def __init__(self) -> None:
        self.count = 0
        self.by_partition: dict[int, int] = {}

    def hit(self, partition: int) -> None:
        self.count += 1
        self.by_partition[partition] = self.by_partition.get(partition, 0) + 1

    def as_dict(self) -> dict[str, int]:
        return {
            "messages_read": self.count,
            "by_partition": dict(sorted(self.by_partition.items())),
        }


@dataclass(frozen=True)
class StoredMessage:
    partition: int
    offset: int
    key: bytes | None
    value: bytes
    headers: dict[str, bytes]

    @property
    def digest_source(self) -> bytes:
        return (self.key or b"") + b"\x00" + self.value


class LocalTopic:
    def __init__(self, path: Path | str) -> None:
        self.conn = sqlite3.connect(str(path))
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(TOPIC_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def append_message(
        self, partition: int, offset: int, message: KafkaMessage
    ) -> StoredMessage:
        headers = {
            name: value.decode("latin-1") for name, value in message.headers.items()
        }
        key = message.key
        if isinstance(key, str):
            key = key.encode("utf-8")
        self.conn.execute(
            "INSERT OR REPLACE INTO messages VALUES (?, ?, ?, ?, ?)",
            (partition, offset, key, message.value, json.dumps(headers)),
        )
        self.conn.commit()
        return StoredMessage(partition, offset, key, message.value, message.headers)

    def fetch(
        self, partition: int, offset: int, meter: ReadMeter | None = None
    ) -> StoredMessage | None:
        row = self.conn.execute(
            "SELECT key, value, headers FROM messages WHERE partition = ? AND offset = ?",
            (partition, offset),
        ).fetchone()
        if row is None:
            return None
        if meter is not None:
            meter.hit(partition)
        headers = {
            name: value.encode("latin-1") for name, value in json.loads(row[2]).items()
        }
        return StoredMessage(partition, offset, row[0], row[1], headers)

    def decode(self, stored: StoredMessage) -> CloudEvent:
        message = KafkaMessage(
            headers=stored.headers, key=stored.key, value=stored.value
        )
        event = from_kafka_event(message)
        assert isinstance(event, CloudEvent)
        return event

    def end_offset(self, partition: int) -> int:
        row = self.conn.execute(
            "SELECT MAX(offset) FROM messages WHERE partition = ?", (partition,)
        ).fetchone()
        return int(row[0])

    def read(
        self, partition: int, offset: int, meter: ReadMeter
    ) -> tuple[StoredMessage, CloudEvent] | None:
        stored = self.fetch(partition, offset, meter)
        if stored is None:
            return None
        return stored, self.decode(stored)

    def assign(self, partition: int, generation: int, worker: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO assignments VALUES (?, ?, ?, ?)",
            (partition, generation, worker, 0.0),
        )
        self.conn.commit()

    def assignment_generation(self, partition: int) -> int:
        row = self.conn.execute(
            "SELECT MAX(generation) FROM assignments WHERE partition = ?",
            (partition,),
        ).fetchone()
        return int(row[0]) if row[0] is not None else 0
