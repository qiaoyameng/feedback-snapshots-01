"""Pumps that feed change streams into a :class:`~fact_table.ledger.FactTable`.

Two execution styles are provided:

* :func:`drain_stream` deterministically drains one finite stream in the current
  thread (used by scenario scripts and tests that need exact ordering);
* :class:`WatchRunner` runs one worker thread per watcher so a delayed listener
  never blocks the other paths;
* :class:`AsyncWatchRunner` is the asyncio equivalent for async test suites.

Batches are applied atomically through :meth:`FactTable.apply_batch`, so a
slow or stalled watcher only delays its own checkpoint and facts.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .ledger import BatchResult, FactTable


@dataclass
class WatchSpec:
    watcher_id: str
    stream: Any
    kind: str = "collection"
    db: str | None = None
    coll: str | None = None
    batch_size: int = 1000
    poll_interval: float = 0.002


@dataclass
class WatchStat:
    watcher_id: str
    received: int = 0
    confirmed: int = 0
    duplicates: int = 0
    control: int = 0
    batches: int = 0
    finished: bool = False
    error: str | None = None
    last_seq: int | None = None
    started_at: float = field(default_factory=time.perf_counter)
    finished_at: float | None = None

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.perf_counter()
        return end - self.started_at


TransitionCallback = Callable[[WatchSpec, Any, Any], None]


def drain_stream(
    table: FactTable,
    watcher_id: str,
    stream: Any,
    *,
    batch_size: int = 1000,
    on_batch: Callable[[BatchResult], None] | None = None,
    record_heads: bool = True,
) -> list[BatchResult]:
    """Drain a finite (scripted) stream to exhaustion in the calling thread."""
    results: list[BatchResult] = []
    pending: list[Mapping[str, Any]] = []
    last_head_token: Any = None

    def flush() -> None:
        nonlocal pending
        if not pending:
            return
        batch_result = table.apply_batch(pending, watcher_id=watcher_id)
        results.append(batch_result)
        if on_batch is not None:
            on_batch(batch_result)
        pending = []

    while True:
        event = stream.try_next()
        if event is None:
            if pending:
                flush()
            if record_heads:
                token = getattr(stream, "resume_token", None)
                if token is not None and token != last_head_token:
                    table.record_head(watcher_id, token=token)
                    last_head_token = token
            if getattr(stream, "exhausted", False):
                break
            continue
        pending.append(event)
        if len(pending) >= batch_size:
            flush()
    flush()
    close = getattr(stream, "close", None)
    if callable(close):
        close()
    return results


class WatchRunner:
    """Thread-per-watcher fan-in runner for dual (or N) listening paths."""

    def __init__(
        self,
        table: FactTable,
        specs: Sequence[WatchSpec],
        *,
        on_transition: TransitionCallback | None = None,
    ) -> None:
        self.table = table
        self.specs: list[WatchSpec] = list(specs)
        self.on_transition = on_transition
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._stats: dict[str, WatchStat] = {
            spec.watcher_id: WatchStat(spec.watcher_id) for spec in self.specs
        }
        self._spec_lock = threading.Lock()

    def add_spec(self, spec: WatchSpec, *, start: bool = True) -> WatchStat:
        with self._spec_lock:
            self.specs.append(spec)
            stat = WatchStat(spec.watcher_id)
            self._stats[spec.watcher_id] = stat
        if start:
            thread = threading.Thread(
                target=self._worker,
                args=(spec, stat),
                name=f"factledger-watch-{spec.watcher_id}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()
        return stat

    def start(self) -> None:
        for spec in self.specs:
            stat = self._stats[spec.watcher_id]
            thread = threading.Thread(
                target=self._worker,
                args=(spec, stat),
                name=f"factledger-watch-{spec.watcher_id}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def _worker(self, spec: WatchSpec, stat: WatchStat) -> None:
        pending: list[Mapping[str, Any]] = []
        last_head_token: Any = None

        def flush() -> None:
            nonlocal pending
            if not pending:
                return
            batch_result = self.table.apply_batch(pending, watcher_id=spec.watcher_id)
            stat.batches += 1
            stat.received += batch_result.received
            stat.confirmed += batch_result.confirmed
            stat.duplicates += batch_result.duplicates
            stat.control += batch_result.control
            if batch_result.results:
                stat.last_seq = batch_result.results[-1].event.seq
            if self.on_transition is not None:
                for item in batch_result.results:
                    for transition in item.transitions:
                        # A user callback must not kill the ingestion pump.
                        with contextlib.suppress(Exception):
                            self.on_transition(spec, item, transition)
            pending = []

        try:
            while not self._stop.is_set():
                try:
                    event = spec.stream.try_next()
                except Exception as exc:  # source failure is recorded on the stat
                    stat.error = f"{type(exc).__name__}: {exc}"
                    break
                if event is None:
                    if pending:
                        flush()
                    token = getattr(spec.stream, "resume_token", None)
                    if token is not None and token != last_head_token:
                        with contextlib.suppress(Exception):
                            self.table.record_head(spec.watcher_id, token=token)
                        last_head_token = token
                    if getattr(spec.stream, "exhausted", False):
                        break
                    self._stop.wait(spec.poll_interval)
                    continue
                pending.append(event)
                if len(pending) >= spec.batch_size:
                    flush()
            flush()
        finally:
            stat.finished = True
            stat.finished_at = time.perf_counter()
            close = getattr(spec.stream, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()

    def stop(self, *, join_timeout: float = 10.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=join_timeout)

    def wait_drained(self, *, timeout: float = 30.0) -> bool:
        """Wait until every worker finishes (finite scripted streams)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(stat.finished for stat in self._stats.values()):
                return True
            time.sleep(0.01)
        return all(stat.finished for stat in self._stats.values())

    def stats(self) -> dict[str, WatchStat]:
        return dict(self._stats)

    def total_confirmed(self) -> int:
        return sum(stat.confirmed for stat in self._stats.values())

    def __enter__(self) -> WatchRunner:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


class AsyncWatchRunner:
    """Asyncio fan-in runner; batch durability is offloaded to a worker thread."""

    def __init__(
        self,
        table: FactTable,
        specs: Sequence[WatchSpec],
        *,
        on_transition: Callable[[WatchSpec, Any, Any], Any] | None = None,
    ) -> None:
        self.table = table
        self.specs = list(specs)
        self.on_transition = on_transition
        self._tasks: list[asyncio.Task[None]] = []
        self._stats: dict[str, WatchStat] = {
            spec.watcher_id: WatchStat(spec.watcher_id) for spec in self.specs
        }
        self._stop = asyncio.Event()

    async def _worker(self, spec: WatchSpec, stat: WatchStat) -> None:
        pending: list[Mapping[str, Any]] = []

        async def flush() -> None:
            nonlocal pending
            if not pending:
                return
            batch = pending
            pending = []
            batch_result = await asyncio.to_thread(self.table.apply_batch, batch, spec.watcher_id)
            stat.batches += 1
            stat.received += batch_result.received
            stat.confirmed += batch_result.confirmed
            stat.duplicates += batch_result.duplicates
            stat.control += batch_result.control
            if batch_result.results:
                stat.last_seq = batch_result.results[-1].event.seq
            if self.on_transition is not None:
                for item in batch_result.results:
                    for transition in item.transitions:
                        result = self.on_transition(spec, item, transition)
                        if asyncio.iscoroutine(result):
                            await result

        try:
            while not self._stop.is_set():
                try:
                    event = await spec.stream.try_next()
                except Exception as exc:  # source failure is recorded on the stat
                    stat.error = f"{type(exc).__name__}: {exc}"
                    break
                if event is None:
                    if pending:
                        await flush()
                    if getattr(spec.stream, "exhausted", False):
                        break
                    await asyncio.sleep(spec.poll_interval)
                    continue
                pending.append(event)
                if len(pending) >= spec.batch_size:
                    await flush()
            await flush()
        finally:
            stat.finished = True
            stat.finished_at = time.perf_counter()
            close = getattr(spec.stream, "close", None)
            if callable(close):
                result = close()
                if asyncio.iscoroutine(result):
                    await result

    def start(self) -> None:
        for spec in self.specs:
            stat = self._stats[spec.watcher_id]
            self._tasks.append(asyncio.create_task(self._worker(spec, stat)))

    async def stop(self) -> None:
        self._stop.set()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def wait_drained(self, *, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(stat.finished for stat in self._stats.values()):
                return True
            await asyncio.sleep(0.01)
        return all(stat.finished for stat in self._stats.values())

    def stats(self) -> dict[str, WatchStat]:
        return dict(self._stats)
