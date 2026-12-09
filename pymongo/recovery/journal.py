"""Append-only lifecycle journal for synced events.

Every observation about an event version is recorded as an immutable
:class:`~pymongo.recovery.model.JournalEntry`. The journal never forgets an
entry, which keeps the original facts of the interrupted sync retrievable
after recovery.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from pymongo.recovery.model import (
    ACK_LOST_DETAIL,
    DuplicateEventConflict,
    EventKey,
    EventState,
    IncomingEvent,
    JournalEntry,
    utc_now,
    validate_transition,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


class RecoveryJournal:
    """Thread-safe record of event lifecycle transitions and batches."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[EventKey, list[JournalEntry]] = {}
        self._events: dict[EventKey, IncomingEvent] = {}
        self._batches: dict[tuple[int, int], set[EventKey]] = {}
        self._latest_version: dict[str, int] = {}

    def record_delivery(self, event: IncomingEvent) -> JournalEntry:
        """Record that a cursor batch delivered an event version.

        Re-delivery of the identical version and payload is a no-op that
        returns the original delivery entry, while still registering the
        cursor batch that carried the re-delivery. A re-sent version with a
        different payload raises :class:`DuplicateEventConflict`.
        """
        with self._lock:
            existing = self._events.get(event.key)
            if existing is not None:
                if existing.payload != event.payload:
                    raise DuplicateEventConflict(event.key)
                self._batches.setdefault((event.cursor_id, event.batch_index), set()).add(event.key)
                return self._entries[event.key][0]

            entry = self._append(event.key, EventState.DELIVERED, event)
            self._events[event.key] = event
            self._batches.setdefault((event.cursor_id, event.batch_index), set()).add(event.key)
            self._latest_version[event.event_id] = max(
                event.version, self._latest_version.get(event.event_id, 0)
            )
            if event.observed_state is EventState.CONSUMED:
                self._append(event.key, EventState.CONSUMED, event)
            return entry

    def mark_consumed(self, key: EventKey) -> JournalEntry:
        """Record that application logic consumed the event version."""
        return self._transition(key, EventState.CONSUMED)

    def mark_write_attempted(self, key: EventKey) -> JournalEntry:
        """Record a write whose receipt did not arrive before the interruption."""
        return self._transition(key, EventState.UNKNOWN, detail=ACK_LOST_DETAIL)

    def confirm_receipt(self, key: EventKey) -> JournalEntry:
        """Record the write receipt that confirms persistence."""
        return self._transition(key, EventState.PERSISTED)

    def _transition(self, key: EventKey, new_state: EventState, detail: str = "") -> JournalEntry:
        with self._lock:
            event = self._events.get(key)
            if event is None:
                raise KeyError(f"unknown event {key.event_id} v{key.version}")
            return self._append(key, new_state, event, detail)

    def _append(
        self,
        key: EventKey,
        new_state: EventState,
        event: IncomingEvent,
        detail: str = "",
    ) -> JournalEntry:
        previous = self.state(key)
        validate_transition(previous, new_state)
        if previous is new_state:
            return self._entries[key][-1]
        entry = JournalEntry(
            key=key,
            state=new_state,
            cursor_id=event.cursor_id,
            batch_index=event.batch_index,
            recorded_at=utc_now(),
            detail=detail,
        )
        self._entries.setdefault(key, []).append(entry)
        return entry

    def state(self, key: EventKey) -> EventState | None:
        entries = self._entries.get(key)
        if not entries:
            return None
        return entries[-1].state

    def entries(self, key: EventKey) -> tuple[JournalEntry, ...]:
        return tuple(self._entries.get(key, ()))

    def event(self, key: EventKey) -> IncomingEvent:
        return self._events[key]

    def all_events(self) -> tuple[IncomingEvent, ...]:
        return tuple(self._events.values())

    def keys(self) -> tuple[EventKey, ...]:
        return tuple(self._entries)

    def unknown_keys(self) -> tuple[EventKey, ...]:
        return tuple(key for key in self._entries if self.state(key) is EventState.UNKNOWN)

    def latest_version(self, event_id: str) -> int | None:
        return self._latest_version.get(event_id)

    def versions_of(self, event_id: str) -> tuple[EventKey, ...]:
        return tuple(
            sorted(
                (key for key in self._entries if key.event_id == event_id),
                key=lambda key: key.version,
            )
        )

    def batches(self) -> tuple[tuple[int, int], ...]:
        """Cursor batches involved in the interrupted sync, in arrival order."""
        return tuple(sorted(self._batches, key=lambda ref: (ref[0], ref[1])))

    def keys_in_batch(self, cursor_id: int, batch_index: int) -> tuple[EventKey, ...]:
        return tuple(self._batches.get((cursor_id, batch_index), ()))

    def keys_in_batches(self, refs: Iterable[tuple[int, int]]) -> tuple[EventKey, ...]:
        keys: set[EventKey] = set()
        for ref in refs:
            keys.update(self._batches.get(ref, ()))
        return tuple(keys)

    def evidence_for(self, key: EventKey) -> list[str]:
        """Human-readable evidence trail reconstructed from raw entries."""
        lines: list[str] = []
        for entry in self.entries(key):
            line = (
                f"{entry.recorded_at.isoformat()} {entry.state.value} "
                f"via cursor {entry.cursor_id} batch {entry.batch_index}"
            )
            if entry.detail:
                line = f"{line} ({entry.detail})"
            lines.append(line)
        return lines

    def snapshot(self) -> Mapping[str, Any]:
        """Immutable-friendly dump of every recorded fact."""
        with self._lock:
            return {
                "entries": [
                    {
                        "event_id": entry.key.event_id,
                        "version": entry.key.version,
                        "state": entry.state.value,
                        "cursor_id": entry.cursor_id,
                        "batch_index": entry.batch_index,
                        "recorded_at": entry.recorded_at.isoformat(),
                        "detail": entry.detail,
                    }
                    for entries in self._entries.values()
                    for entry in entries
                ],
                "events": [
                    {
                        "event_id": event.event_id,
                        "version": event.version,
                        "payload": dict(event.payload),
                        "cursor_id": event.cursor_id,
                        "batch_index": event.batch_index,
                    }
                    for event in self._events.values()
                ],
            }
