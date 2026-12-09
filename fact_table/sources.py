"""In-process stand-ins for MongoDB change streams.

``ScriptedChangeLog`` is a deterministic, replayable source that mirrors the
shape and ordering guarantees of a MongoDB change-stream backend:

* every entry is a change document with a resume token ``_id``;
* streams filter by database/collection namespace (like
  ``Database.watch`` / ``Collection.watch``) and may receive audience-scoped
  control events such as ``invalidate``;
* reopening a stream from a persisted checkpoint token resumes *after* that
  position, and the number of emitted events is counted so recovery re-read
  ratios can be measured;
* :class:`DelayGate` models a temporarily lagging listener without sleeping
  in the processing path.

These fakes let the whole rename / dual-listener / crash-recovery / throughput
scenario run under plain pytest with no live MongoDB server.  The same engine
drives real pymongo streams via :mod:`fact_table.pymongo_adapter`.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .model import build_token, token_seq


class DelayGate:
    """A gate that withholds events until released.

    ``hold`` keeps the gate closed until :meth:`release` is called or the
    optional wall-clock delay elapses.  Polling streams call :meth:`is_open`
    (non-blocking), so a delayed watcher never blocks the other watchers.
    """

    def __init__(self, *, delay_seconds: float | None = None) -> None:
        self._event = threading.Event()
        self._deadline = time.monotonic() + delay_seconds if delay_seconds is not None else None

    def release(self) -> None:
        self._event.set()

    def is_open(self) -> bool:
        if self._event.is_set():
            return True
        if self._deadline is not None and time.monotonic() >= self._deadline:
            self._event.set()
            return True
        return False

    async def wait_open(self, poll_interval: float = 0.005) -> None:
        while not self.is_open():
            await asyncio.sleep(poll_interval)


@dataclass
class ScriptedChangeLog:
    """Ordered script of change documents acting as the source oplog."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    total_emitted: int = 0

    def add(self, change: Mapping[str, Any]) -> dict[str, Any]:
        entry = dict(change)
        seq = entry.get("seq")
        if seq is None:
            seq = len(self.entries) + 1
            entry["seq"] = seq
        entry["seq"] = int(seq)
        if not isinstance(entry.get("_id"), Mapping):
            entry["_id"] = build_token(entry["seq"])
        self.entries.append(entry)
        return entry

    def add_many(self, changes: Iterable[Mapping[str, Any]]) -> None:
        for change in changes:
            self.add(change)

    def __len__(self) -> int:
        return len(self.entries)

    def open_stream(
        self,
        watcher_id: str,
        *,
        db: str | None = None,
        coll: str | None = None,
        database_watch: bool = False,
        resume_after: Mapping[str, Any] | int | None = None,
        start_after: Mapping[str, Any] | int | None = None,
        gate: DelayGate | None = None,
        name: str | None = None,
    ) -> ScriptedChangeStream:
        position = resume_after if resume_after is not None else start_after
        if isinstance(position, int):
            start_seq = position
        else:
            start_seq = token_seq(position)
        if start_seq is None:
            start_seq = 0
        return ScriptedChangeStream(
            log=self,
            watcher_id=watcher_id,
            db=db,
            coll=coll,
            database_watch=database_watch or coll is None,
            start_seq=start_seq,
            gate=gate,
            name=name or watcher_id,
        )


class ScriptedChangeStream:
    """A finite, resumable fake change stream with read counting."""

    def __init__(
        self,
        *,
        log: ScriptedChangeLog,
        watcher_id: str,
        db: str | None,
        coll: str | None,
        database_watch: bool,
        start_seq: int,
        gate: DelayGate | None,
        name: str,
    ) -> None:
        self.log = log
        self.watcher_id = watcher_id
        self.db = db
        self.coll = coll
        self.database_watch = database_watch
        self.gate = gate
        self.name = name
        self.emitted = 0
        self.polls = 0
        self.closed = False
        self._start_seq = start_seq
        self._items = [
            entry
            for entry in log.entries
            if int(entry["seq"]) > start_seq and self._matches(entry, watcher_id)
        ]
        self._cursor = 0
        self._last_token: Mapping[str, Any] | None = None

    def _matches(self, entry: Mapping[str, Any], watcher_id: str) -> bool:
        audience = entry.get("_audience")
        if isinstance(audience, str):
            audience = (audience,)
        if audience:
            return watcher_id in tuple(audience)
        namespace = entry.get("ns")
        namespace = namespace if isinstance(namespace, Mapping) else {}
        entry_db = namespace.get("db")
        entry_coll = namespace.get("coll")
        if self.database_watch:
            return self.db is None or entry_db == self.db
        return entry_db == self.db and entry_coll == self.coll

    @property
    def resume_token(self) -> Mapping[str, Any] | None:
        return self._last_token

    @property
    def exhausted(self) -> bool:
        return self._cursor >= len(self._items)

    def _next_item(self) -> Mapping[str, Any] | None:
        if self.gate is not None and not self.gate.is_open():
            return None
        if self._cursor >= len(self._items):
            return None
        entry = self._items[self._cursor]
        self._cursor += 1
        self.emitted += 1
        self.log.total_emitted += 1
        self._last_token = entry.get("_id") if isinstance(entry.get("_id"), Mapping) else None
        # A real collection change stream terminates after its invalidate event.
        if entry.get("operationType") == "invalidate":
            self._cursor = len(self._items)
            self.closed = True
        return entry

    def try_next(self) -> Mapping[str, Any] | None:
        self.polls += 1
        return self._next_item()

    def close(self) -> None:
        self.closed = True

    def __iter__(self) -> ScriptedChangeStream:
        return self

    def __next__(self) -> Mapping[str, Any]:
        item = self.try_next()
        if item is None:
            raise StopIteration
        return item


class AsyncScriptedChangeStream:
    """Async counterpart of :class:`ScriptedChangeStream`."""

    def __init__(self, sync_stream: ScriptedChangeStream) -> None:
        self._sync = sync_stream

    @classmethod
    def open(
        cls,
        log: ScriptedChangeLog,
        watcher_id: str,
        **kwargs: Any,
    ) -> AsyncScriptedChangeStream:
        return cls(log.open_stream(watcher_id, **kwargs))

    @property
    def resume_token(self) -> Mapping[str, Any] | None:
        return self._sync.resume_token

    @property
    def exhausted(self) -> bool:
        return self._sync.exhausted

    @property
    def emitted(self) -> int:
        return self._sync.emitted

    async def try_next(self) -> Mapping[str, Any] | None:
        self._sync.polls += 1
        if self._sync.gate is not None and not self._sync.gate.is_open():
            return None
        return self._sync._next_item()

    async def close(self) -> None:
        self._sync.close()

    def __aiter__(self) -> AsyncScriptedChangeStream:
        return self

    async def __anext__(self) -> Mapping[str, Any]:
        item = await self.try_next()
        if item is None:
            raise StopAsyncIteration
        return item


def make_change(
    seq: int,
    operation_type: str,
    *,
    db: str = "ingest",
    coll: str | None = "raw_events",
    to: Mapping[str, Any] | None = None,
    document_key: Mapping[str, Any] | None = None,
    full_document: Any = None,
    origin_id: str | None = None,
    audience: tuple[str, ...] | None = None,
    token: Mapping[str, Any] | None = None,
    cluster_time: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Build one Mongo-shaped change document for scenarios and tests."""
    change: dict[str, Any] = {
        "_id": token or build_token(seq),
        "operationType": operation_type,
        "clusterTime": {"T": cluster_time[0], "I": cluster_time[1]}
        if cluster_time
        else {"T": 1_800_000_000 + seq // 1000, "I": seq % 1000},
        "seq": seq,
    }
    if coll is not None or operation_type != "invalidate":
        ns: dict[str, Any] = {"db": db}
        if coll is not None:
            ns["coll"] = coll
        change["ns"] = ns
    if to is not None:
        change["to"] = dict(to)
    if document_key is not None:
        change["documentKey"] = dict(document_key)
    if full_document is not None:
        change["fullDocument"] = full_document
    if origin_id is not None:
        change["origin_id"] = origin_id
    if audience is not None:
        change["_audience"] = list(audience)
    return change
