"""Verified, out-of-order delivery for MessagePack batch streams.

Events are small MessagePack maps::

    {"type": "dict", "device": "a", "batch": "b1",
     "version": 3, "fields": ["order_id", "amount"]}

    {"type": "row", "device": "a", "batch": "b1",
     "row": 7, "dict": 3, "values": [42, 12.5]}

    {"type": "seal", "device": "a", "batch": "b1",
     "rows": 8, "digest": <16-byte blake2b digest>}

A row may carry ``"columns": [...]`` inline instead of ``"dict"``.  Dictionaries,
rows and seals may arrive in any order, and batches from several devices may be
interleaved freely.

Identity and confirmation
-------------------------

* A batch is ``(device, batch)``.
* A dictionary version is scoped to its batch: ``(device, batch, version)``.
  Equal version numbers in two batches never share fields.
* A row identity is ``(device, batch, row)``.  A repeated identity is a
  duplicate only when its decoded value digest also matches.  A changed value
  is a conflict, never a duplicate and never published.
* A batch confirms independently, as soon as it has a legal seal: rows
  ``0 .. rows-1`` present exactly once, each resolved against its own batch's
  dictionary or inline columns, no conflicts, and a matching optional digest.
  A confirmed batch never waits for an older incomplete one.

Only fingerprints are kept: row value digests, raw event digests, consumed byte
spans, and the column snapshot in force for each row.  Decoded row values are
discarded.  Pending metadata and receipt history are each bounded to 64 MiB by
default, so unknown rows cannot be accumulated without limit to gain speed.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from .exceptions import OutOfData

DEFAULT_MAX_PENDING_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_RECEIPT_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_ANOMALIES = 2_000_000

_ROW_COST = 640
_DICT_COST = 320
_RECEIPT_ROW_COST = 640


class DeliveryError(Exception):
    """Base class for delivery engine errors."""


class ResumeMismatch(DeliveryError):
    """The caller resumed at an offset other than the last consumed one."""


class CapacityError(DeliveryError):
    """A bounded metadata budget would be exceeded."""


class MalformedEvent(DeliveryError):
    """A decoded event is not a structurally valid delivery event."""


@dataclass(frozen=True, slots=True)
class RowReceipt:
    """What was actually consumed for one published row."""

    device: Any
    batch: Any
    row: int
    dict_version: int | None
    columns: tuple[str, ...]
    value_digest: bytes
    raw_digest: bytes
    variants: tuple[bytes, ...]
    variant_spans: tuple[tuple[int, int], ...]
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class BatchReceipt:
    """Publication receipt for a confirmed batch."""

    device: Any
    batch: Any
    seal_digest: bytes
    digest: bytes
    start: int
    end: int
    rows: tuple[RowReceipt, ...]


@dataclass(frozen=True, slots=True)
class BatchStatus:
    """A batch preview, confirmed or still awaiting evidence."""

    device: Any
    batch: Any
    confirmed: bool
    sealed: bool
    rows_expected: int | None
    rows_received: int
    highest_row: int
    missing_ranges: tuple[tuple[int, int], ...]
    missing_dict_versions: tuple[int, ...]
    conflicts: tuple[int, ...]
    unresolved_rows: tuple[int, ...]
    duplicates: int
    receipt: BatchReceipt | None


@dataclass(frozen=True, slots=True)
class Anomaly:
    """Auditable evidence about a stream problem."""

    kind: str
    device: Any
    batch: Any
    row: int | None
    detail: str
    offset: int
    raw_digest: bytes | None = None
    value_digest: bytes | None = None


@dataclass(frozen=True, slots=True)
class Processed:
    """One consumed event and the side effects it caused."""

    start: int
    end: int
    event: Any
    confirmations: tuple[BatchReceipt, ...]
    anomalies: tuple[Anomaly, ...]


def _as_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return str(value).encode("utf-8")


def _digest(data: bytes) -> bytes:
    return hashlib.blake2b(data, digest_size=16).digest()


def canonical_digest(value: Any) -> bytes:
    """Digest of a decoded value, independent of its physical encoding."""

    return _digest(_canonical(value))


def _canonical(value: Any) -> bytes:
    kind = type(value)
    if value is None:
        return b"n"
    if kind is bool:
        return b"b1" if value else b"b0"
    if kind is int:
        return b"i" + str(value).encode("ascii")
    if kind is float:
        return b"f" + repr(value).encode("ascii")
    if kind is str:
        return b"s" + value.encode("utf-8")
    if kind is bytes:
        return b"y" + value
    if kind in (list, tuple):
        return b"[" + b"".join(_canonical(item) + b"," for item in value)
    if kind is dict:
        items = sorted((_canonical(key), _canonical(item)) for key, item in value.items())
        return b"{" + b"".join(key + b":" + item + b";" for key, item in items) + b"}"
    return b"o" + (f"{kind.__module__}.{kind.__qualname__}:{value!r}").encode("utf-8")


def _row_index(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise MalformedEvent("row must be a non-negative integer")
    return value


def _dict_version(value: Any) -> int:
    if type(value) is not int:
        raise MalformedEvent("dict version must be an integer")
    return value


def _seal_digest(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, str):
        try:
            return bytes.fromhex(value)
        except ValueError:
            raise MalformedEvent("seal digest must be bytes or a hex string")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    raise MalformedEvent("seal digest must be bytes or a hex string")


def _columns(value: Any, what: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise MalformedEvent(f"{what} must be a list")
    columns = []
    for column in value:
        if isinstance(column, bytes):
            columns.append(column.decode("utf-8"))
        elif isinstance(column, str):
            columns.append(column)
        else:
            raise MalformedEvent(f"{what} entries must be str or bytes")
    if len(set(columns)) != len(columns):
        raise MalformedEvent(f"{what} contains duplicate columns")
    return tuple(columns)


def _field(event: dict, key: str) -> Any:
    if key not in event:
        raise MalformedEvent(f"event is missing {key!r}")
    return event[key]


def _event_type(event: dict) -> str:
    value = _field(event, "type")
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if value not in ("dict", "row", "seal"):
        raise MalformedEvent(f"unknown event type {value!r}")
    return value


def _batch_digest(device: Any, batch: Any, rows: "OrderedDict[int, _Row]") -> bytes:
    payload = bytearray(b"B\0")
    payload += _as_bytes(device) + b"\0" + _as_bytes(batch) + b"\0"
    payload += str(len(rows)).encode("ascii") + b"\0"
    for index in sorted(rows):
        payload += str(index).encode("ascii") + b"\0" + rows[index].value_digest + b"\0"
    return _digest(bytes(payload))


def compute_batch_digest(device: Any, batch: Any, row_values: Any) -> bytes:
    """Compute the digest accepted by a seal ``digest`` field.

    ``row_values`` maps row indices to decoded values (usually lists).
    """

    if isinstance(row_values, dict):
        items = sorted(row_values.items())
    else:
        items = list(enumerate(row_values))
    payload = bytearray(b"B\0")
    payload += _as_bytes(device) + b"\0" + _as_bytes(batch) + b"\0"
    payload += str(len(items)).encode("ascii") + b"\0"
    for index, value in items:
        payload += str(_row_index(index)).encode("ascii") + b"\0"
        payload += canonical_digest(value) + b"\0"
    return _digest(bytes(payload))


@dataclass(slots=True)
class _Row:
    row: int
    version: int | None
    columns: tuple[str, ...] | None
    value_digest: bytes
    raw_digest: bytes
    variants: list[bytes]
    variant_spans: list[tuple[int, int]]
    start: int
    end: int
    cost: int


@dataclass(slots=True)
class _Seal:
    total: int
    digest: bytes
    start: int
    end: int


@dataclass(slots=True)
class _Batch:
    device: Any
    batch: Any
    dicts: dict[int, tuple[str, ...]]
    rows: OrderedDict[int, _Row]
    conflicts: dict[int, _Row]
    seal: _Seal | None
    duplicates: int
    pending_bytes: int
    dict_bytes: int
    confirmed: BatchReceipt | None = None


class DeliveryEngine:
    """Incremental receiver for interleaved MessagePack batch streams.

    :meth:`feed` appends bytes; :meth:`next_event` applies one complete event
    and returns a :class:`Processed` with its exact span, confirmations and
    anomalies.  :meth:`process` drains all complete events.

    ``max_pending_bytes`` bounds metadata of unconfirmed rows;
    ``max_receipt_bytes`` bounds retained receipts; ``max_anomalies`` bounds the
    evidence log.  An event that would exceed a budget raises
    :class:`CapacityError` before any of its state is recorded.
    """

    _max_input = 100 * 1024 * 1024

    def __init__(
        self,
        *,
        max_pending_bytes: int = DEFAULT_MAX_PENDING_BYTES,
        max_receipt_bytes: int = DEFAULT_MAX_RECEIPT_BYTES,
        max_anomalies: int = DEFAULT_MAX_ANOMALIES,
    ):
        if max_pending_bytes <= 0:
            raise ValueError("max_pending_bytes must be positive")
        if max_receipt_bytes <= 0:
            raise ValueError("max_receipt_bytes must be positive")
        if max_anomalies < 0:
            raise ValueError("max_anomalies must be non-negative")
        self.max_pending_bytes = max_pending_bytes
        self.max_receipt_bytes = max_receipt_bytes
        self.max_anomalies = max_anomalies

        self._unpacker: Any = None
        self._stream_base = 0
        self._window = bytearray()
        self._window_base = 0
        self._cursor = 0

        self._batches: OrderedDict[tuple, _Batch] = OrderedDict()
        self._confirmed: OrderedDict[tuple, BatchReceipt] = OrderedDict()
        self._starts: dict[tuple, int] = {}
        self._ends: dict[tuple, int] = {}
        self._pending_bytes = 0
        self._receipt_bytes = 0
        self._anomalies: list[Anomaly] = []
        self._undo: list | None = None

    # ------------------------------------------------------------------
    # Stream plumbing

    def _new_unpacker(self) -> Any:
        from . import Unpacker

        return Unpacker(raw=False, strict_map_key=False, max_buffer_size=self._max_input)

    def resume(self, cursor: int) -> None:
        """Accept continuation exactly at the last consumed offset."""

        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        if cursor != self._cursor:
            raise ResumeMismatch(
                f"resume cursor {cursor} does not match last consumed offset {self._cursor}"
            )
        if self._unpacker is not None:
            return
        self._unpacker = self._new_unpacker()
        self._stream_base = cursor
        self._window_base = cursor
        self._window = bytearray()

    @property
    def cursor(self) -> int:
        """Offset of the next unconsumed byte."""

        return self._cursor

    @property
    def pending_input(self) -> int:
        """Bytes buffered past the last complete event (a truncated tail)."""

        return len(self._window)

    def feed(self, data: Any, *, cursor: int | None = None) -> int:
        """Append bytes and return the stream offset just past them."""

        if cursor is not None:
            self.resume(cursor)
        if self._unpacker is None:
            if self._cursor:
                raise ResumeMismatch("feed() requires an explicit cursor after resume()")
            self.resume(0)
        payload = bytes(memoryview(data))
        if len(self._window) + len(payload) > self._max_input:
            raise CapacityError(
                f"input buffering would exceed {self._max_input} bytes; "
                "the partial event is too large to retain"
            )
        self._unpacker.feed(payload)
        self._window += payload
        return self._window_base + len(self._window)

    def _take(self) -> tuple[Any, int, int, bytes] | None:
        if self._unpacker is None:
            return None
        try:
            event = self._unpacker.unpack()
        except OutOfData:
            return None
        relative_end = self._unpacker.tell()
        end = self._stream_base + relative_end
        start = self._cursor
        if end < start:
            raise DeliveryError("unpacker reported a backwards offset")
        first = start - self._window_base
        last = end - self._window_base
        if first < 0 or last > len(self._window):
            raise DeliveryError("consumed span is outside the retained window")
        raw = bytes(self._window[first:last])
        del self._window[:last]
        self._window_base = end
        self._cursor = end
        return event, start, end, raw

    def next_event(self) -> Processed:
        """Apply one complete event or raise :class:`OutOfData`.

        The bytes of a complete object are consumed even if its event is
        malformed or exceeds a budget, but no partial state from it is
        retained.  The raised error is the evidence; nothing is skipped
        silently.
        """

        taken = self._take()
        if taken is None:
            raise OutOfData("no complete event is buffered")
        event, start, end, raw = taken
        before_receipts = set(self._confirmed)
        before_anomalies = len(self._anomalies)
        self._undo = []
        try:
            self._apply(event, start, end, raw)
        except BaseException:
            self._rollback()
            raise
        finally:
            self._undo = None
        confirmations = tuple(
            receipt for key, receipt in self._confirmed.items() if key not in before_receipts
        )
        anomalies = tuple(self._anomalies[before_anomalies:])
        return Processed(start, end, event, confirmations, anomalies)

    def _later(self, action) -> None:
        if self._undo is not None:
            self._undo.append(action)

    def _rollback(self) -> None:
        while self._undo:
            self._undo.pop()()

    def process(self) -> list[Processed]:
        """Apply every complete buffered event, in stream order."""

        out = []
        while True:
            try:
                out.append(self.next_event())
            except OutOfData:
                return out

    def end_of_stream(self) -> None:
        """Record truncation at the cursor and drop the partial tail."""

        pending = self.pending_input
        if pending:
            self._record(
                "truncated",
                None,
                None,
                None,
                f"{pending} bytes past the last consumed event were truncated and dropped",
                self._cursor,
            )
            self._window.clear()
            self._window_base = self._cursor
            self._unpacker = None

    # ------------------------------------------------------------------
    # Apply one event

    def _record(self, kind, device, batch, row, detail, offset, raw_digest=None, value_digest=None):
        if self.max_anomalies and len(self._anomalies) >= self.max_anomalies:
            raise CapacityError(f"anomaly log would exceed {self.max_anomalies} entries")
        self._anomalies.append(
            Anomaly(kind, device, batch, row, detail, offset, raw_digest, value_digest)
        )
        self._later(self._anomalies.pop)

    def _batch(self, device, batch, start) -> _Batch:
        key = (device, batch)
        state = self._batches.get(key)
        if state is None:
            state = _Batch(device, batch, {}, OrderedDict(), {}, None, 0, 0, 0)
            self._batches[key] = state
            self._starts[key] = start

            def undo_new():
                self._batches.pop(key, None)
                self._starts.pop(key, None)
                self._ends.pop(key, None)

            self._later(undo_new)
        return state

    def _apply(self, event: Any, start: int, end: int, raw: bytes) -> None:
        if not isinstance(event, dict):
            raise MalformedEvent("stream event must be a MessagePack map")
        kind = _event_type(event)
        device = _field(event, "device")
        batch = _field(event, "batch")
        try:
            hash((device, batch))
        except TypeError:
            raise MalformedEvent("device and batch must be hashable")
        key = (device, batch)
        if key in self._confirmed:
            self._apply_late(kind, event, device, batch, start, end, raw)
            self._ends[key] = end
            return
        if kind == "dict":
            self._apply_dict(event, device, batch, start)
        elif kind == "row":
            self._apply_row(event, device, batch, start, end, raw)
        else:
            self._apply_seal(event, device, batch, start, end)
        self._ends[key] = end
        self._confirm_if_ready(key)

    def _apply_late(self, kind, event, device, batch, start, end, raw) -> None:
        receipt = self._confirmed[(device, batch)]
        raw_digest = _digest(raw)
        if kind != "row":
            self._record(
                "late_" + kind,
                device,
                batch,
                None,
                f"{kind} arrived after the batch was confirmed",
                start,
                raw_digest,
            )
            return
        try:
            index = _row_index(event.get("row"))
        except MalformedEvent:
            self._record(
                "late_row",
                device,
                batch,
                None,
                "late row has no valid row index",
                start,
                raw_digest,
            )
            return
        if index >= len(receipt.rows):
            self._record(
                "late_row",
                device,
                batch,
                index,
                "late row lies outside the confirmed range",
                start,
                raw_digest,
            )
            return
        published = receipt.rows[index]
        value_digest = canonical_digest(event.get("values"))
        if value_digest != published.value_digest:
            self._record(
                "conflict_after_confirmation",
                device,
                batch,
                index,
                "published row resent with a different business value",
                start,
                raw_digest,
                value_digest,
            )
        elif raw_digest != published.raw_digest:
            self._record(
                "reencoded_after_confirmation",
                device,
                batch,
                index,
                "published row resent with the same value in a different physical encoding",
                start,
                raw_digest,
                value_digest,
            )
        else:
            self._record(
                "duplicate_after_confirmation",
                device,
                batch,
                index,
                "published row resent byte-for-byte",
                start,
                raw_digest,
                value_digest,
            )

    def _apply_dict(self, event, device, batch, start) -> None:
        version = _dict_version(_field(event, "version"))
        columns = _columns(_field(event, "fields"), "fields")
        state = self._batch(device, batch, start)
        current = state.dicts.get(version)
        if current is None:
            cost = _DICT_COST + 16 * len(columns)
            self._charge(cost)
            state.dicts[version] = columns
            state.dict_bytes += cost
            resolved = []
            for row in state.rows.values():
                if row.version == version and row.columns is None:
                    row.columns = columns
                    resolved.append(row)

            def undo_dict():
                state.dicts.pop(version, None)
                state.dict_bytes -= cost
                for row in resolved:
                    row.columns = None

            self._later(undo_dict)
            return
        if current != columns:
            self._record(
                "dict_correction",
                device,
                batch,
                None,
                f"dict version {version} corrected from {list(current)!r} to {list(columns)!r}",
                start,
                _digest(repr(list(columns)).encode("utf-8")),
            )
            previous = state.dicts[version]
            resolved = []
            for row in state.rows.values():
                if row.version == version and row.columns is None:
                    row.columns = columns
                    resolved.append(row)
            state.dicts[version] = columns

            def undo_correction():
                state.dicts[version] = previous
                for row in resolved:
                    row.columns = None

            self._later(undo_correction)

    def _charge(self, cost: int) -> None:
        if self._pending_bytes + cost > self.max_pending_bytes:
            raise CapacityError(
                f"pending metadata would exceed {self.max_pending_bytes} bytes; "
                "seal or correct pending batches before accepting more"
            )
        self._pending_bytes += cost

        def undo_charge():
            self._pending_bytes -= cost

        self._later(undo_charge)

    def _apply_row(self, event, device, batch, start, end, raw) -> None:
        index = _row_index(_field(event, "row"))
        values = _field(event, "values")
        version = None
        columns = None
        if "dict" in event:
            version = _dict_version(event["dict"])
        if "columns" in event:
            if version is not None:
                raise MalformedEvent("row must not carry both dict and columns")
            columns = _columns(event["columns"], "columns")
        if version is None and columns is None:
            raise MalformedEvent("row needs a dict version or inline columns")

        state = self._batch(device, batch, start)
        value_digest = canonical_digest(values)
        raw_digest = _digest(raw)

        existing = state.rows.get(index)
        if existing is not None:
            self._row_resend(state, existing, value_digest, raw_digest, start, end)
            return
        conflict = state.conflicts.get(index)
        if conflict is not None:
            detail = (
                "repeated value matches the first recorded value"
                if value_digest == conflict.value_digest
                else "row identity already carried a different business value"
            )
            kind = "duplicate" if value_digest == conflict.value_digest else "conflict"
            self._record(kind, device, batch, index, detail, start, raw_digest, value_digest)
            return

        if version is not None and columns is None:
            columns = state.dicts.get(version)
        cost = _ROW_COST + len(raw_digest)
        self._charge(cost)
        row = _Row(
            index,
            version,
            columns,
            value_digest,
            raw_digest,
            [raw_digest],
            [(start, end)],
            start,
            end,
            cost,
        )
        state.rows[index] = row
        state.pending_bytes += cost

        def undo_row():
            state.rows.pop(index, None)
            state.pending_bytes -= cost

        self._later(undo_row)

    def _row_resend(self, state, existing, value_digest, raw_digest, start, end) -> None:
        index = existing.row
        state.duplicates += 1
        self._later(lambda: setattr(state, "duplicates", state.duplicates - 1))
        if value_digest != existing.value_digest:
            state.conflicts[index] = existing
            self._later(lambda: state.conflicts.pop(index, None))
            self._record(
                "conflict",
                state.device,
                state.batch,
                index,
                "row identity resent with a different business value; "
                "the changed copy is quarantined and not published",
                start,
                raw_digest,
                value_digest,
            )
            return
        if raw_digest != existing.raw_digest:
            if raw_digest not in existing.variants:
                cost = len(raw_digest)
                self._charge(cost)
                existing.variants.append(raw_digest)
                existing.variant_spans.append((start, end))
                existing.cost += cost
                state.pending_bytes += cost

                def undo_variant():
                    existing.variants.pop()
                    existing.variant_spans.pop()
                    existing.cost -= cost
                    state.pending_bytes -= cost

                self._later(undo_variant)
            self._record(
                "reencoded",
                state.device,
                state.batch,
                index,
                "row resent with the same value in a different physical encoding",
                start,
                raw_digest,
                value_digest,
            )
        else:
            self._record(
                "duplicate",
                state.device,
                state.batch,
                index,
                "row resent byte-for-byte",
                start,
                raw_digest,
                value_digest,
            )

    def _apply_seal(self, event, device, batch, start, end) -> None:
        total = _field(event, "rows")
        if type(total) is not int or total < 0:
            raise MalformedEvent("seal rows must be a non-negative integer")
        digest = _seal_digest(event.get("digest"))
        state = self._batch(device, batch, start)
        if state.seal is None:
            state.seal = _Seal(total, digest, start, end)
            self._later(lambda: setattr(state, "seal", None))
            return
        if state.seal.total != total:
            self._record(
                "seal_conflict",
                device,
                batch,
                None,
                f"seal declared {state.seal.total} rows first and {total} rows again",
                start,
                digest,
            )
        elif digest and state.seal.digest and digest != state.seal.digest:
            self._record(
                "seal_digest_conflict",
                device,
                batch,
                None,
                "two seals for this batch carry different digests",
                start,
                digest,
            )
        elif digest and not state.seal.digest:
            state.seal.digest = digest
            self._later(lambda: setattr(state.seal, "digest", b""))

    # ------------------------------------------------------------------
    # Confirmation and inspection

    def _confirm_if_ready(self, key) -> None:
        state = self._batches[key]
        if state.confirmed is not None or state.seal is None:
            return
        total = state.seal.total
        rows = state.rows
        if len(rows) != total or state.conflicts:
            return
        if any(row.columns is None for row in rows.values()):
            return
        computed = _batch_digest(state.device, state.batch, rows)
        if state.seal.digest and computed != state.seal.digest:
            self._record(
                "seal_mismatch",
                state.device,
                state.batch,
                None,
                "computed batch digest does not match the seal",
                state.seal.start,
                computed,
            )
            return
        receipt = self._finish(state, computed)
        backed_up = (
            OrderedDict(state.rows),
            dict(state.dicts),
            dict(state.conflicts),
            state.pending_bytes,
            state.dict_bytes,
        )
        state.confirmed = receipt
        self._confirmed[key] = receipt
        self._receipt_bytes += self._estimate(receipt)
        self._pending_bytes -= state.pending_bytes + state.dict_bytes
        state.pending_bytes = 0
        state.dict_bytes = 0
        state.rows.clear()
        state.dicts.clear()
        state.conflicts.clear()
        self._trim_receipts()

        def undo_confirmation():
            rows, dicts, conflicts, pending, dict_bytes = backed_up
            state.rows = rows
            state.dicts = dicts
            state.conflicts = conflicts
            state.pending_bytes = pending
            state.dict_bytes = dict_bytes
            state.confirmed = None
            self._confirmed.pop(key, None)
            self._pending_bytes += pending + dict_bytes

        self._later(undo_confirmation)

    def _finish(self, state: _Batch, computed: bytes) -> BatchReceipt:
        rows = tuple(
            RowReceipt(
                device=state.device,
                batch=state.batch,
                row=index,
                dict_version=row.version,
                columns=row.columns,
                value_digest=row.value_digest,
                raw_digest=row.raw_digest,
                variants=tuple(row.variants),
                variant_spans=tuple(row.variant_spans),
                start=row.start,
                end=row.end,
            )
            for index in sorted(state.rows)
            for row in (state.rows[index],)
        )
        key = (state.device, state.batch)
        return BatchReceipt(
            state.device,
            state.batch,
            state.seal.digest,
            computed,
            self._starts[key],
            self._ends[key],
            rows,
        )

    def _estimate(self, receipt: BatchReceipt) -> int:
        size = 160
        for row in receipt.rows:
            size += _RECEIPT_ROW_COST + 16 * len(row.columns) + 16 * len(row.variants)
        return size

    def _trim_receipts(self) -> None:
        """Report, without mutating, that history is over budget.

        Receipts are publication evidence.  They are never evicted behind the
        caller's back; over-budget history is surfaced instead.
        """
        while self._receipt_bytes > self.max_receipt_bytes and self._confirmed:
            key, receipt = next(iter(self._confirmed.items()))
            self._record(
                "receipt_evicted",
                key[0],
                key[1],
                None,
                "receipt history is over max_receipt_bytes; raise the budget to retain it",
                self._cursor,
            )
            self._receipt_bytes -= self._estimate(receipt)
            self._confirmed.popitem(last=False)
            self._starts.pop(key, None)
            self._ends.pop(key, None)
            self._batches.pop(key, None)

    def status(self, device: Any, batch: Any) -> BatchStatus:
        """Preview what is proven and what still needs evidence."""

        key = (device, batch)
        receipt = self._confirmed.get(key)
        if receipt is not None:
            total = len(receipt.rows)
            return BatchStatus(
                device,
                batch,
                True,
                True,
                total,
                total,
                total - 1,
                (),
                (),
                (),
                (),
                self._batches[key].duplicates,
                receipt,
            )
        state = self._batches.get(key)
        if state is None:
            return BatchStatus(device, batch, False, False, None, 0, -1, (), (), (), (), 0, None)
        total = state.seal.total if state.seal else None
        highest = max(state.rows, default=-1)
        unresolved = tuple(sorted(i for i, row in state.rows.items() if row.columns is None))
        versions = sorted(
            version
            for version in {
                row.version
                for row in state.rows.values()
                if row.columns is None and row.version is not None
            }
            if version not in state.dicts
        )
        limit = total if total is not None else highest + 1
        missing = tuple(_contiguous_missing(limit, state.rows))
        return BatchStatus(
            device,
            batch,
            False,
            state.seal is not None,
            total,
            len(state.rows),
            highest,
            missing,
            tuple(versions),
            tuple(sorted(state.conflicts)),
            unresolved,
            state.duplicates,
            None,
        )

    def statuses(self) -> list[BatchStatus]:
        """Preview every batch known to the engine."""

        return [self.status(device, batch) for device, batch in self._batches]

    @property
    def receipts(self) -> dict[tuple, BatchReceipt]:
        """Currently retained publication receipts."""

        return dict(self._confirmed)

    @property
    def anomalies(self) -> tuple[Anomaly, ...]:
        return tuple(self._anomalies)


def _contiguous_missing(total: int, rows: dict) -> list[tuple[int, int]]:
    gaps = []
    first = None
    for index in range(total):
        if index in rows:
            if first is not None:
                gaps.append((first, index - 1))
                first = None
        elif first is None:
            first = index
    if first is not None:
        gaps.append((first, total - 1))
    return gaps
