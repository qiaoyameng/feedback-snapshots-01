"""Append-only event store with an activity index.

The journal ``<name>.events.jsonl`` is the source of truth: one marshmallow
envelope per line.  A rebuildable sidecar ``<name>.index.json`` maps each
activity to the byte offsets of its events and records the idempotency keys,
the next sequence number and the published month snapshots.

Because the index carries offsets, reopening the journal to touch one activity
never deserializes an unrelated activity body: the store seeks straight to the
matching lines.  ``records_read`` counts the event bodies actually passed
through marshmallow, which makes the read-amplification difference observable.
"""

from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass
from pathlib import Path

from .ledger import LedgerState
from .models import Event, PublishedSnapshot
from .schemas import (
    SnapshotSchema,
    dump_event,
    load_event,
    load_legacy_record,
)


@dataclass
class StoreMetrics:
    records_read: int = 0
    bytes_read: int = 0

    def reset(self) -> None:
        self.records_read = 0
        self.bytes_read = 0


class EventStore:
    def __init__(self, directory: str | os.PathLike[str], name: str = "ledger") -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.name = name
        self.journal_path = self.directory / f"{name}.events.jsonl"
        self.index_path = self.directory / f"{name}.index.json"
        self._offsets: dict[str, list[int]] = {}
        self._event_ids: set[str] = set()
        self._seq_by_id: dict[str, int] = {}
        self._next_seq = 0
        self._published: dict[str, list[PublishedSnapshot]] = {}
        self.metrics = StoreMetrics()
        self._reload_index()

    @property
    def next_seq(self) -> int:
        return self._next_seq

    def has_event(self, event_id: str) -> bool:
        return event_id in self._event_ids

    def _reload_index(self) -> None:
        if not self.index_path.exists():
            if self.journal_path.exists():
                self._rebuild_index()
            return
        payload = json.loads(self.index_path.read_text(encoding="utf-8"))
        self._offsets = {
            activity: list(offsets)
            for activity, offsets in payload["offsets"].items()
        }
        self._seq_by_id = dict(payload["seq_by_id"])
        self._event_ids = set(self._seq_by_id)
        self._next_seq = payload["next_seq"]
        snapshots = SnapshotSchema(many=True).load(payload["published"])
        self._published: dict[str, list[PublishedSnapshot]] = {}
        for snapshot in snapshots:
            self._published.setdefault(snapshot.month, []).append(snapshot)

    def _rebuild_index(self) -> None:
        """Full scan of the journal; used when the sidecar is missing."""
        self._offsets = {}
        self._seq_by_id = {}
        self._next_seq = 0
        with self.journal_path.open("rb") as handle:
            for line in handle:
                if not line.strip():
                    continue
                offset = handle.tell() - len(line)
                record = json.loads(line)
                event = self._deserialize(record)
                self._index_event(
                    event.event_id, event.activity_id, offset, self._next_seq
                )
                self._next_seq += 1
        self.flush_index()

    def _index_event(
        self, event_id: str, activity_id: str, offset: int, seq: int
    ) -> None:
        self._event_ids.add(event_id)
        self._seq_by_id[event_id] = seq
        self._offsets.setdefault(activity_id, []).append(offset)

    def _deserialize(self, record: dict, seq: int | None = None) -> Event:
        self.metrics.records_read += 1
        if record.get("type") == "legacy_issue":
            event = load_legacy_record(record)
        else:
            event = load_event(record)
        if seq is not None:
            event = dataclasses.replace(event, seq=seq)
        return event

    def append(self, event: Event) -> int:
        """Append an event.

        A redelivered ``event_id`` is skipped without touching the journal and
        its existing sequence number is returned.
        """
        if event.event_id in self._event_ids:
            return self._seq_by_id[event.event_id]
        payload = dump_event(event)
        line = json.dumps(payload, sort_keys=True).encode("utf-8") + b"\n"
        with self.journal_path.open("ab") as handle:
            offset = handle.tell()
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        seq = self._next_seq
        self._next_seq += 1
        self._index_event(event.event_id, event.activity_id, offset, seq)
        return seq

    def append_many(self, events: list[Event]) -> list[int]:
        return [self.append(event) for event in events]

    def _iter_all(self):
        seq = 0
        with self.journal_path.open("rb") as handle:
            for line in handle:
                if not line.strip():
                    continue
                self.metrics.bytes_read += len(line)
                yield self._deserialize(json.loads(line), seq)
                seq += 1

    def _iter_activity(self, activity_id: str):
        offsets = self._offsets.get(activity_id, ())
        with self.journal_path.open("rb") as handle:
            for offset in offsets:
                handle.seek(offset)
                line = handle.readline()
                self.metrics.bytes_read += len(line)
                record = json.loads(line)
                yield self._deserialize(
                    record, self._seq_by_id[record["event_id"]]
                )

    def load_all(self) -> LedgerState:
        """Full reopen: fold every event body in journal order."""
        state = LedgerState()
        for event in self._iter_all():
            state.apply(event)
        return state

    def read_all_events(self) -> list[Event]:
        """Deserialize every journal event in order."""
        return list(self._iter_all())

    def read_activity_events(self, activity_id: str) -> list[Event]:
        return list(self._iter_activity(activity_id))

    def load_activity(self, activity_id: str) -> LedgerState:
        """Fold only the events of one activity, via its offset index."""
        state = LedgerState()
        for event in self._iter_activity(activity_id):
            state.apply(event)
        return state

    def known_activities(self) -> list[str]:
        return sorted(self._offsets)

    def journal_size(self) -> int:
        return self.journal_path.stat().st_size if self.journal_path.exists() else 0

    def publish(self, month: str, state: LedgerState) -> PublishedSnapshot:
        snapshot = PublishedSnapshot(
            month=month,
            seq=self._next_seq,
            positions=state.month_report(month),
        )
        self._published.setdefault(month, []).append(snapshot)
        self.flush_index()
        return snapshot

    def published_months(self) -> list[str]:
        return sorted(self._published)

    def published_revisions(self, month: str) -> list[PublishedSnapshot]:
        return list(self._published.get(month, ()))

    def published_report(
        self, month: str, revision: int = -1
    ) -> dict[str, dict[str, object]]:
        revisions = self._published[month]
        snapshot = revisions[revision]
        return {
            activity: dict(steps) for activity, steps in snapshot.positions.items()
        }

    def is_published(self, month: str) -> bool:
        return month in self._published

    def flush_index(self) -> None:
        snapshots = [
            snapshot
            for month in sorted(self._published)
            for snapshot in self._published[month]
        ]
        payload = {
            "offsets": self._offsets,
            "seq_by_id": self._seq_by_id,
            "next_seq": self._next_seq,
            "published": SnapshotSchema(many=True).dump(snapshots),
        }
        tmp_path = self.index_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(payload, sort_keys=True), encoding="utf-8"
        )
        os.replace(tmp_path, self.index_path)

    def close(self) -> None:
        self.flush_index()
