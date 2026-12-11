"""Generation-scoped coalescing of byte-range reads.

One ledger is kept per ``(bucket, object, generation)``.  Callers that overlap
and arrive in the same event-loop turn share one source span, so bytes two
callers need are requested from the backend once.  A cancelled caller only
drops its own waiter while other waiters keep the span alive.

Every request receives a receipt recording the bytes handed to that caller
and the source ranges issued for it.  Receipts stay on the reader, so a later
audit can reconcile deliveries against network reads without fetching again.
Completed spans are retained for known generations, which is what lets an
audit report undelivered requests without re-reading blocks already known to
be valid.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
from typing import Callable, Iterable, Optional

Span = tuple[int, int]
SpanList = list[Span]
Ranges = list[tuple[int, int]]
Fetcher = Callable[[Ranges], object]


@dataclasses.dataclass(frozen=True)
class RangeReceipt:
    """What one caller asked for and what it actually received.

    ``network_ranges`` are the source ranges requested for this caller,
    expressed as ``(offset, length)``.  A receipt with ``state == "failed"``
    or ``"cancelled"`` has no delivered bytes, and ``error`` says why.
    Receipts are immutable snapshots.
    """

    request_id: int
    bucket: str
    object_name: str
    generation: object
    requested_start: int
    requested_end: int
    delivered_start: int
    delivered_end: int
    delivered: bytes
    network_ranges: tuple[tuple[int, int], ...]
    state: str
    error: Optional[BaseException] = None

    @property
    def requested(self) -> tuple[int, int]:
        return self.requested_start, self.requested_end

    @property
    def delivered_range(self) -> tuple[int, int]:
        return self.delivered_start, self.delivered_end

    @property
    def delivered_bytes(self) -> int:
        return len(self.delivered)

    @property
    def delivered_fully(self) -> bool:
        return self.state == "delivered"

    def as_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "bucket": self.bucket,
            "object_name": self.object_name,
            "generation": self.generation,
            "requested": self.requested,
            "delivered_range": self.delivered_range,
            "delivered_bytes": self.delivered_bytes,
            "network_ranges": self.network_ranges,
            "state": self.state,
            "error": self.error,
        }


@dataclasses.dataclass
class _Span:
    start: int
    end: int
    data: Optional[bytes] = None
    error: Optional[BaseException] = None
    network_ranges: list[tuple[int, int]] = dataclasses.field(default_factory=list)
    done: bool = False


@dataclasses.dataclass
class _Waiter:
    request_id: int
    bucket: str
    object_name: str
    generation: object
    start: int
    end: int
    future: asyncio.Future
    fetch: Fetcher
    fetch_complete: Optional[Fetcher]
    network_ranges: list[tuple[int, int]] = dataclasses.field(default_factory=list)
    state: str = "pending"
    error: Optional[BaseException] = None
    delivered: bytes = b""


class _ObjectState:
    def __init__(self, key, retain=True):
        self.key = key
        self.retain = retain
        self.spans: list[_Span] = []
        self.waiters: dict[int, _Waiter] = {}
        self.wanted: SpanList = []
        self.receipts: list[RangeReceipt] = []
        self.flush_task: Optional[asyncio.Task] = None
        self.lock = asyncio.Lock()
        self.closed = False


def _merge_intervals(intervals: Iterable[Span]) -> SpanList:
    """Merge overlapping or touching intervals into ascending spans."""
    merged: SpanList = []
    for start, end in sorted(intervals, key=lambda item: item[0]):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _subtract_intervals(
    intervals: Iterable[Span], covered: Iterable[Span]
) -> SpanList:
    """Return the parts of ``intervals`` not contained in ``covered``."""
    remaining = _merge_intervals(intervals)
    cuts = _merge_intervals(covered)
    if not cuts:
        return remaining
    result: SpanList = []
    for start, end in remaining:
        cur = start
        for cut_start, cut_end in cuts:
            if cut_end <= cur:
                continue
            if cut_start >= end:
                break
            if cut_start > cur:
                result.append((cur, min(cut_start, end)))
            cur = max(cur, cut_end)
            if cur >= end:
                break
        if cur < end:
            result.append((cur, end))
    return result


class RangeReader:
    """Coalesce overlapping byte-range reads by known object generation."""

    def __init__(self, fs=None, max_cached_bytes: int = 64 * 1024 * 1024):
        self._fs = fs
        self._max_cached_bytes = max_cached_bytes
        self._states: dict[tuple, _ObjectState] = {}
        self._request_ids = itertools.count(1)
        self._closed = False

    @staticmethod
    def _generation_key(generation):
        return None if generation is None else str(generation)

    def _state_key(self, bucket, object_name, generation):
        return (bucket, object_name, self._generation_key(generation))

    def _get_state(self, bucket, object_name, generation) -> _ObjectState:
        key = self._state_key(bucket, object_name, generation)
        state = self._states.get(key)
        if state is None:
            state = _ObjectState(key, retain=generation is not None)
            self._states[key] = state
        return state

    async def read(
        self,
        *,
        bucket: str,
        object_name: str,
        generation,
        start: int,
        end: int,
        fetch: Fetcher,
        fetch_complete: Optional[Fetcher] = None,
    ) -> bytes:
        """Read ``[start, end)`` from a known generation.

        ``fetch`` takes a list of ``(offset, length)`` ranges and returns one
        entry per range: either bytes, or ``(bytes, requested_ranges)``.
        A short entry is completed by requesting only that span's remaining
        tail under the same generation before returning.  ``fetch_complete``
        is an optional fallback for a fetcher that raises ``BufferError`` on a
        short write.  Cancelling this coroutine removes only this request.
        """
        results = await self.read_many(
            requests=[(start, end)],
            bucket=bucket,
            object_name=object_name,
            generation=generation,
            fetch=fetch,
            fetch_complete=fetch_complete,
        )
        return results[0]

    async def read_many(
        self,
        *,
        requests: list[tuple[int, int]],
        bucket: str,
        object_name: str,
        generation,
        fetch: Fetcher,
        fetch_complete: Optional[Fetcher] = None,
    ) -> list[bytes]:
        if self._closed:
            raise RuntimeError("RangeReader is closed.")
        state = self._get_state(bucket, object_name, generation)
        if state.closed:
            raise RuntimeError("RangeReader state is closed.")

        normalized = [(max(0, start), max(0, end)) for start, end in requests]
        if any(end < start for start, end in normalized):
            raise ValueError("Range end must not precede start.")
        if not normalized:
            return []

        waiters = [
            _Waiter(
                request_id=next(self._request_ids),
                bucket=bucket,
                object_name=object_name,
                generation=generation,
                start=start,
                end=end,
                future=asyncio.get_running_loop().create_future(),
                fetch=fetch,
                fetch_complete=fetch_complete,
            )
            for start, end in normalized
        ]

        async with state.lock:
            for waiter in waiters:
                state.waiters[waiter.request_id] = waiter
            # Complete spans are covered. In-flight spans also cover a waiter
            # that their planned interval fully contains: that waiter can be
            # served from the bytes already being fetched.
            covered = [
                (span.start, span.end)
                for span in state.spans
                if span.done and span.error is None
            ]
            in_flight = [
                (span.start, span.end) for span in state.spans if not span.done
            ]
            for waiter in waiters:
                if waiter.end <= waiter.start:
                    continue
                missing_for_waiter = _subtract_intervals(
                    [(waiter.start, waiter.end)], covered
                )
                if not any(
                    span_start <= lo and hi <= span_end
                    for lo, hi in missing_for_waiter
                    for span_start, span_end in in_flight
                ):
                    state.wanted.extend(missing_for_waiter)
            if state.wanted and state.flush_task is None:
                state.flush_task = asyncio.create_task(self._flush(state))
            if not state.wanted:
                self._complete_waiters(state)

        try:
            outcomes = await asyncio.gather(
                *(asyncio.shield(waiter.future) for waiter in waiters)
            )
        except BaseException:
            await self._cancel_waiters(state, waiters)
            raise
        # Return exactly the bytes handed to each waiter; callers bind the
        # result to the range they asked for, not to the source plan.
        return list(outcomes)

    async def wait_idle(self, *, bucket, object_name, generation):
        """Wait for this generation's in-flight source reads to finish.

        Used before releasing a resource (such as an MRD pool) that the
        fetcher closes over.  A late caller may join or start a span while
        this waits, so re-check until neither a task nor a pending request
        remains.  Cancelling this caller does not cancel the shared reads.
        """
        state = self._get_state(bucket, object_name, generation)
        while True:
            async with state.lock:
                task = state.flush_task
                pending = state.wanted
            if task is None or task.done():
                if not pending:
                    return
                # A task is about to be (re)scheduled; yield and re-check.
                await asyncio.sleep(0)
                continue
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done():
                    return
                raise

    async def record_failure(
        self,
        *,
        bucket: str,
        object_name: str,
        generation,
        start: int,
        end: int,
        error: BaseException,
    ) -> RangeReceipt:
        """Record a request that could not reach the reader.

        Used when the selected generation is unavailable before any source
        read starts, so an audit can still identify the undelivered request.
        It does not touch spans already known to be valid.
        """
        state = self._get_state(bucket, object_name, generation)
        receipt = RangeReceipt(
            request_id=next(self._request_ids),
            bucket=bucket,
            object_name=object_name,
            generation=generation,
            requested_start=start,
            requested_end=end,
            delivered_start=start,
            delivered_end=start,
            delivered=b"",
            network_ranges=(),
            state="failed",
            error=error,
        )
        async with state.lock:
            state.receipts.append(receipt)
        return receipt

    async def _cancel_waiters(self, state, waiters):
        async with state.lock:
            for waiter in waiters:
                if waiter.state != "pending":
                    continue
                waiter.state = "cancelled"
                state.waiters.pop(waiter.request_id, None)
                self._record_waiter(state, waiter)
            # Only stop source reads once no waiter is left.  Another caller
            # waiting on the same generation keeps every span alive.
            if not state.waiters and state.flush_task is not None:
                state.wanted.clear()
                state.flush_task.cancel()

    def _record_waiter(self, state: _ObjectState, waiter: _Waiter):
        receipt = RangeReceipt(
            request_id=waiter.request_id,
            bucket=waiter.bucket,
            object_name=waiter.object_name,
            generation=waiter.generation,
            requested_start=waiter.start,
            requested_end=waiter.end,
            delivered_start=waiter.start,
            delivered_end=waiter.start + len(waiter.delivered),
            delivered=waiter.delivered,
            network_ranges=tuple(waiter.network_ranges),
            state=waiter.state,
            error=waiter.error,
        )
        state.receipts.append(receipt)
        return receipt

    async def _flush(self, state: _ObjectState):
        """Plan and run source spans until no pending request is left."""
        try:
            # Yield once so callers starting in the same event-loop turn
            # register their ranges before the source plan is made.  Without
            # this, the first caller starts a read before the second arrives.
            await asyncio.sleep(0)
            while True:
                async with state.lock:
                    wanted = state.wanted
                    state.wanted = []
                    covered = [
                        (span.start, span.end)
                        for span in state.spans
                        if span.done and span.error is None
                    ]
                    missing = _subtract_intervals(wanted, covered)
                    if not missing:
                        self._complete_waiters(state)
                        if not state.wanted:
                            return
                        continue
                    spans = [
                        _Span(start=start, end=end)
                        for start, end in _merge_intervals(missing)
                    ]
                    state.spans.extend(spans)
                    waiter = next(
                        (
                            item
                            for item in state.waiters.values()
                            if item.state == "pending"
                        ),
                        None,
                    )
                if waiter is None:
                    for span in spans:
                        span.error = asyncio.CancelledError()
                        span.done = True
                else:
                    try:
                        await self._run_spans(
                            state,
                            spans,
                            waiter.fetch,
                            waiter.fetch_complete,
                        )
                    except asyncio.CancelledError:
                        for span in spans:
                            if not span.done:
                                span.error = asyncio.CancelledError()
                                span.done = True
                        raise
                async with state.lock:
                    self._complete_waiters(state)
                    if not state.wanted:
                        return
        finally:
            async with state.lock:
                state.flush_task = None
                if state.wanted and not state.closed:
                    state.flush_task = asyncio.create_task(self._flush(state))

    async def _run_spans(self, state, spans, fetch, fetch_complete):
        ranges = [(span.start, span.end - span.start) for span in spans]
        try:
            try:
                results = list(await fetch(ranges))
            except BufferError:
                if fetch_complete is None:
                    raise
                results = list(await fetch_complete(ranges))
            if len(results) != len(spans):
                raise RuntimeError("Fetcher returned the wrong number of ranges.")
            for span, result in zip(spans, results):
                if isinstance(result, BaseException):
                    raise result
                if isinstance(result, tuple):
                    data, source_ranges = result
                    span.network_ranges.extend(source_ranges or [])
                else:
                    data = result
                if not span.network_ranges:
                    span.network_ranges.append((span.start, span.end - span.start))
                data = await self._complete_span(
                    span, data, fetch, fetch_complete, state=state
                )
                span.data = data
                span.done = True
        except asyncio.CancelledError:
            for span in spans:
                if not span.done:
                    span.error = asyncio.CancelledError()
                    span.done = True
            raise
        except BaseException as exc:
            for span in spans:
                if not span.done:
                    span.error = exc
                    span.done = True

    async def _complete_span(
        self, span: _Span, data: bytes, fetch, fetch_complete, *, state=None
    ) -> bytes:
        """Complete a short source response without changing the span.

        Only this span's missing tail is requested, under the same
        generation.  An empty response cannot fill the span's prefix (for
        example, an older waiter split the span and this response is for a
        suffix), so the whole span is requested once more before reporting a
        short read rather than retrying without bound.
        """
        expected = span.end - span.start
        data = bytes(data or b"")
        if len(data) > expected:
            return data[:expected]
        if not data and expected and state is not None:
            return await self._replace_empty_span(span, fetch, fetch_complete)
        parts = [data]
        received = len(data)
        while 0 < received < expected:
            tail_offset = span.start + received
            tail_length = expected - received
            try:
                try:
                    results = list(await fetch([(tail_offset, tail_length)]))
                except BufferError:
                    if fetch_complete is None:
                        raise
                    results = list(await fetch_complete([(tail_offset, tail_length)]))
            except BufferError as exc:
                raise BufferError(
                    f"Buffer incomplete: Expected {expected} bytes but "
                    f"only populated {received}."
                ) from exc
            if len(results) != 1:
                raise RuntimeError("Fetcher returned the wrong number of ranges.")
            result = results[0]
            if isinstance(result, tuple):
                tail, source_ranges = result
                span.network_ranges.extend(source_ranges)
            else:
                tail = result
                span.network_ranges.append((tail_offset, tail_length))
            if isinstance(tail, BaseException):
                raise tail
            tail = bytes(tail or b"")
            if len(tail) > tail_length:
                tail = tail[:tail_length]
            if not tail:
                raise BufferError(
                    f"Buffer incomplete: Expected {expected} bytes but "
                    f"only populated {received}."
                )
            parts.append(tail)
            received += len(tail)
        if received == 0 and expected:
            raise BufferError(
                f"Buffer incomplete: Expected {expected} bytes but "
                "only populated 0."
            )
        return b"".join(parts)

    async def _replace_empty_span(self, span, fetch, fetch_complete):
        """Request the whole span once after an empty response."""
        length = span.end - span.start
        try:
            try:
                results = list(await fetch([(span.start, length)]))
            except BufferError:
                if fetch_complete is None:
                    raise
                results = list(await fetch_complete([(span.start, length)]))
        except BufferError as exc:
            raise BufferError(
                f"Buffer incomplete: Expected {length} bytes but "
                "only populated 0."
            ) from exc
        if len(results) != 1:
            raise RuntimeError("Fetcher returned the wrong number of ranges.")
        result = results[0]
        if isinstance(result, tuple):
            data, source_ranges = result
            span.network_ranges.extend(source_ranges)
        else:
            data = result
            span.network_ranges.append((span.start, length))
        if isinstance(data, BaseException):
            raise data
        data = bytes(data or b"")
        if len(data) > length:
            data = data[:length]
        if not data:
            raise BufferError(
                f"Buffer incomplete: Expected {length} bytes but only populated 0."
            )
        if len(data) < length:
            return await self._complete_span(span, data, fetch, fetch_complete)
        return data

    def _coverage_for(self, state: _ObjectState, waiter: _Waiter):
        return [
            span
            for span in state.spans
            if span.start < waiter.end and span.end > waiter.start
        ]

    def _complete_waiters(self, state: _ObjectState):
        for waiter in list(state.waiters.values()):
            if waiter.state != "pending":
                continue
            spans = self._coverage_for(state, waiter)
            if any(not span.done for span in spans):
                continue
            error = next(
                (span.error for span in spans if span.error is not None), None
            )
            if error is not None:
                waiter.state = "failed"
                waiter.error = error
                self._record_waiter(state, waiter)
                state.waiters.pop(waiter.request_id, None)
                if not waiter.future.done():
                    waiter.future.set_exception(error)
                continue
            pieces = []
            for span in sorted(spans, key=lambda item: item.start):
                lo = max(waiter.start, span.start)
                hi = min(waiter.end, span.end)
                if hi > lo:
                    pieces.append(span.data[lo - span.start : hi - span.start])
            delivered = b"".join(pieces)
            if len(delivered) < waiter.end - waiter.start:
                continue
            waiter.delivered = delivered
            waiter.state = "delivered"
            waiter.network_ranges = [
                item for span in spans for item in span.network_ranges
            ]
            self._record_waiter(state, waiter)
            state.waiters.pop(waiter.request_id, None)
            if not waiter.future.done():
                waiter.future.set_result(delivered)
        self._prune(state)

    def _prune(self, state: _ObjectState):
        if state.waiters:
            return
        if not state.retain:
            state.spans.clear()
            return
        total = sum(
            len(span.data) for span in state.spans if span.done and span.data
        )
        while total > self._max_cached_bytes:
            index = next(
                (i for i, span in enumerate(state.spans) if span.done and span.data),
                None,
            )
            if index is None:
                break
            span = state.spans.pop(index)
            total -= len(span.data or b"")

    def receipts(
        self,
        *,
        generation=None,
        bucket=None,
        object_name=None,
        state: str | None = None,
    ) -> list[RangeReceipt]:
        """All recorded receipts, optionally filtered by identity or outcome."""
        generation_key = self._generation_key(generation)
        out = []
        for state_obj in self._states.values():
            key_bucket, key_object, key_generation = state_obj.key
            if bucket is not None and bucket != key_bucket:
                continue
            if object_name is not None and object_name != key_object:
                continue
            if generation is not None and generation_key != key_generation:
                continue
            for receipt in state_obj.receipts:
                if state is None or receipt.state == state:
                    out.append(receipt)
        return out

    def undelivered(
        self, *, generation=None, bucket=None, object_name=None
    ) -> list[RangeReceipt]:
        """Receipts for requests that were not delivered."""
        return [
            receipt
            for receipt in self.receipts(
                generation=generation, bucket=bucket, object_name=object_name
            )
            if receipt.state != "delivered"
        ]

    def known_blocks(
        self, *, generation=None, bucket=None, object_name=None
    ) -> list[tuple[int, int]]:
        """Completed source spans for the selected generation(s)."""
        generation_key = self._generation_key(generation)
        blocks = []
        for state_obj in self._states.values():
            key_bucket, key_object, key_generation = state_obj.key
            if bucket is not None and bucket != key_bucket:
                continue
            if object_name is not None and object_name != key_object:
                continue
            if generation is not None and generation_key != key_generation:
                continue
            blocks.extend(
                (span.start, span.end)
                for span in state_obj.spans
                if span.done and span.error is None
            )
        return blocks

    def audit(self, *, generation=None, bucket=None, object_name=None) -> dict:
        """A snapshot suitable for reconciliation.

        ``receipts`` carries per-request delivery and source ranges;
        ``undelivered`` lists requests that were not handed their bytes;
        ``known_blocks`` records spans already complete, so an audit can tell
        which requests are still missing without reading those blocks again.
        """
        receipts = self.receipts(
            generation=generation, bucket=bucket, object_name=object_name
        )
        return {
            "receipts": receipts,
            "undelivered": [r for r in receipts if r.state != "delivered"],
            "known_blocks": self.known_blocks(
                generation=generation, bucket=bucket, object_name=object_name
            ),
        }

    async def close(self):
        if self._closed:
            return
        self._closed = True
        tasks = []
        for state in self._states.values():
            state.closed = True
            if state.flush_task is not None:
                tasks.append(state.flush_task)
                state.flush_task = None
            state.wanted.clear()
            for waiter in state.waiters.values():
                if waiter.state == "pending":
                    waiter.state = "failed"
                    waiter.error = RuntimeError("RangeReader is closed.")
                    self._record_waiter(state, waiter)
                    if not waiter.future.done():
                        waiter.future.set_exception(waiter.error)
            state.waiters.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._states.clear()


# Descriptive aliases for callers that prefer a role-oriented name.
RangeReadCoordinator = RangeReader
GenerationRangeReader = RangeReader
