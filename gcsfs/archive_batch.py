"""Generation-scoped archive reads with per-file receipts.

The module implements the small, deliberately explicit layer that sits between
an archive index and GCS byte-range reads:

* :class:`GenerationIndex` is bound to one object *generation* and lists the
  byte ranges that belong to a department (or to individual original records);
* :class:`ArchiveBatch` reads only those approved ranges, parses CSV records
  from the bytes that were actually received, and records what happened in a
  :class:`SubmissionReceipt`;
* a missing index is a *pending* submission, never an empty result;
* an index for a different generation than the one requested by the caller is
  also pending, and the receipt says which (older) index was received;
* a server that ignores ``Range`` is reported as a bounded-read failure and its
  body is never accepted as a completed read.

Byte ranges use Python's half-open convention: ``ByteRange(0, 4096)`` covers
bytes ``0 .. 4095``.  ``ByteRange.from_value`` also accepts the inclusive
``"0-4095"`` string form and ``offset``/``length`` or ``start``/``end``
mappings.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Protocol, Sequence

# ---------------------------------------------------------------------------
# Status and reason vocabulary
# ---------------------------------------------------------------------------

PENDING = "pending"
PARTIAL = "partial"
COMPLETE = "complete"
FAILED = "failed"

REASON_INDEX_MISSING = "index_missing"
REASON_INDEX_GENERATION_MISMATCH = "index_generation_mismatch"
REASON_BODY_MISSING = "body_missing"
REASON_NO_RECORDS = "no_matching_records"
REASON_RANGE_UNAVAILABLE = "range_unavailable"
REASON_BOUNDED_READ_FAILED = "bounded_read_failed"
REASON_MISSING_ORIGINAL_IDS = "missing_original_ids"
REASON_INVALID_SUBMISSION = "invalid_submission"


__all__ = [
    "PENDING",
    "PARTIAL",
    "COMPLETE",
    "FAILED",
    "REASON_INDEX_MISSING",
    "REASON_INDEX_GENERATION_MISMATCH",
    "REASON_BODY_MISSING",
    "REASON_NO_RECORDS",
    "REASON_RANGE_UNAVAILABLE",
    "REASON_BOUNDED_READ_FAILED",
    "REASON_MISSING_ORIGINAL_IDS",
    "REASON_INVALID_SUBMISSION",
    "ArchiveBatchError",
    "RangeReadError",
    "BoundedReadError",
    "GenerationUnavailableError",
    "ByteRange",
    "as_ranges",
    "union_ranges",
    "subtract_ranges",
    "IndexEntry",
    "GenerationIndex",
    "RangeChunk",
    "RangeSource",
    "InMemoryRangeSource",
    "LocalRangeSource",
    "GCSRangeSource",
    "OriginalRecord",
    "parse_csv_records",
    "ranges_for_offsets",
    "SubmissionReceipt",
    "render_receipts",
    "PageCursor",
    "Submission",
    "ArchiveOrder",
    "ArchiveBatch",
]


class ArchiveBatchError(Exception):
    """Base class for archive-batch failures."""


class RangeReadError(ArchiveBatchError):
    """A byte range could not be read."""


class BoundedReadError(RangeReadError):
    """The server did not honour a bounded ``Range`` request."""


class GenerationUnavailableError(RangeReadError):
    """The requested object generation is not available."""


# ---------------------------------------------------------------------------
# Byte ranges
# ---------------------------------------------------------------------------

_RANGE_RE = re.compile(r"^\s*(?:bytes\s*=\s*)?(\d+)\s*([-:])\s*(\d+)\s*$")


@dataclass(frozen=True, order=True)
class ByteRange:
    """A half-open byte interval ``[start, end)``."""

    start: int
    end: int

    def __post_init__(self):
        if not isinstance(self.start, int) or not isinstance(self.end, int):
            raise TypeError("byte range bounds must be integers")
        if self.start < 0:
            raise ValueError(f"byte range start must be non-negative: {self.start}")
        if self.end <= self.start:
            raise ValueError(
                f"empty or reversed byte range: [{self.start}, {self.end})"
            )

    @property
    def length(self) -> int:
        return self.end - self.start

    def __contains__(self, other: object) -> bool:
        if isinstance(other, ByteRange):
            return self.start <= other.start and other.end <= self.end
        return False

    def intersects(self, other: "ByteRange") -> bool:
        return self.start < other.end and other.start < self.end

    def intersection(self, other: "ByteRange") -> "ByteRange | None":
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        return ByteRange(start, end) if start < end else None

    def adjacent_to(self, other: "ByteRange") -> bool:
        return self.end == other.start or other.end == self.start

    def to_inclusive(self) -> str:
        """The GCS/HTTP spelling, whose end is inclusive."""
        return f"bytes={self.start}-{self.end - 1}"

    def to_dict(self) -> dict[str, int]:
        return {"offset": self.start, "length": self.length}

    def to_string(self) -> str:
        return f"{self.start}-{self.end}"

    def __str__(self) -> str:
        return f"[{self.start}, {self.end})"

    @classmethod
    def from_value(cls, value: Any) -> "ByteRange":
        """Accept the spellings used by index, receipt and handover documents.

        * ``ByteRange`` is returned unchanged;
        * ``"0-4095"`` is inclusive, while ``"0:4096"`` is half-open;
        * a mapping with ``offset`` and ``length``;
        * a mapping with ``start`` and ``end`` (half-open), or ``first`` and
          ``last`` (inclusive);
        * a two-item sequence ``(start, end)`` (half-open).
        """
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            match = _RANGE_RE.match(value)
            if not match:
                raise ValueError(f"invalid byte range string: {value!r}")
            start = int(match.group(1))
            end = int(match.group(3))
            if match.group(2) == "-":
                # GCS/HTTP spelling is inclusive; a single position ("1-1")
                # covers exactly that byte.
                end += 1
            return cls(start, end)
        if isinstance(value, Mapping):
            if "offset" in value and "length" in value:
                offset = int(value["offset"])
                length = int(value["length"])
                return cls(offset, offset + length)
            if "start" in value and "end" in value:
                start = int(value["start"])
                end = int(value["end"])
                # ``end`` is half-open unless ``inclusive`` is explicitly set.
                if value.get("inclusive"):
                    end += 1
                return cls(start, end)
            if "first" in value and "last" in value:
                return cls(int(value["first"]), int(value["last"]) + 1)
            if "range" in value:
                return cls.from_value(value["range"])
            raise ValueError(f"invalid byte range mapping: {value!r}")
        if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
            if len(value) != 2:
                raise ValueError(f"invalid byte range sequence: {value!r}")
            return cls(int(value[0]), int(value[1]))
        raise TypeError(f"cannot interpret {value!r} as a byte range")


def as_ranges(values: Any) -> tuple[ByteRange, ...]:
    """Coerce a single range or an iterable of ranges into a tuple."""
    if values is None:
        return ()
    if isinstance(values, (ByteRange, str, Mapping)):
        return (ByteRange.from_value(values),)
    return tuple(ByteRange.from_value(value) for value in values)


def union_ranges(ranges: Iterable[ByteRange]) -> tuple[ByteRange, ...]:
    """Sort and merge overlapping or adjacent ranges."""
    ordered = sorted(ranges)
    if not ordered:
        return ()
    merged = [ordered[0]]
    for current in ordered[1:]:
        last = merged[-1]
        if current.start <= last.end:
            if current.end > last.end:
                merged[-1] = ByteRange(last.start, current.end)
        else:
            merged.append(current)
    return tuple(merged)


def subtract_ranges(
    ranges: Iterable[ByteRange], covered: Iterable[ByteRange]
) -> tuple[ByteRange, ...]:
    """Return the parts of ``ranges`` not covered by ``covered``."""
    coverage = union_ranges(covered)
    remaining: list[ByteRange] = []
    for original in union_ranges(ranges):
        pieces = [original]
        for block in coverage:
            next_pieces: list[ByteRange] = []
            for piece in pieces:
                if not piece.intersects(block):
                    next_pieces.append(piece)
                    continue
                if piece.start < block.start:
                    next_pieces.append(ByteRange(piece.start, block.start))
                if block.end < piece.end:
                    next_pieces.append(ByteRange(block.end, piece.end))
            pieces = next_pieces
        remaining.extend(pieces)
    return union_ranges(remaining)


def _range_payload(ranges: Iterable[ByteRange]) -> list[dict[str, int]]:
    return [item.to_dict() for item in ranges]


def _range_text(ranges: Iterable[ByteRange]) -> list[str]:
    return [item.to_string() for item in ranges]


# ---------------------------------------------------------------------------
# Generation-bound index
# ---------------------------------------------------------------------------


def _coerce_generation(value: Any) -> int:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"invalid generation: {value!r}")
    return int(value)


@dataclass(frozen=True)
class IndexEntry:
    """One department's record byte ranges within one archive generation."""

    ranges: tuple[ByteRange, ...]
    department: str | None = None
    record_ids: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "ranges", union_ranges(as_ranges(self.ranges)))
        object.__setattr__(self, "record_ids", tuple(self.record_ids or ()))
        object.__setattr__(self, "metadata", dict(self.metadata or {}))

    def to_dict(self) -> dict[str, Any]:
        body = {"ranges": _range_payload(self.ranges)}
        if self.department is not None:
            body["department"] = self.department
        if self.record_ids:
            body["record_ids"] = list(self.record_ids)
        if self.metadata:
            body["metadata"] = dict(self.metadata)
        return body

    @classmethod
    def from_value(cls, value: Any) -> "IndexEntry":
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            if "ranges" in value or "range" in value:
                ranges = value.get("ranges", value.get("range"))
            elif any(
                key in value
                for key in ("offset", "start", "first", "begin")
            ):
                ranges = (value,)
            else:
                ranges = ()
            return cls(
                ranges=as_ranges(ranges),
                department=value.get("department"),
                record_ids=tuple(value.get("record_ids", value.get("ids", ()))),
                metadata=value.get("metadata", {}),
            )
        return cls(ranges=as_ranges(value))


@dataclass(frozen=True)
class GenerationIndex:
    """An index issued for exactly one object generation.

    ``scope`` is normally the department name.  ``entries`` maps that scope to
    the byte ranges it owns; a flat ``{"scope": ..., "ranges": ...}`` document
    is also accepted by :meth:`from_dict`.
    """

    generation: int
    object_name: str = ""
    entries: Mapping[str, IndexEntry] = field(default_factory=dict)
    issued_at: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "generation", _coerce_generation(self.generation))
        if self.generation is None:
            raise ValueError("generation index must be bound to a generation")
        normalized: dict[str, IndexEntry] = {}
        for scope, entry in (self.entries or {}).items():
            normalized[str(scope)] = IndexEntry.from_value(entry)
        object.__setattr__(self, "entries", normalized)
        object.__setattr__(self, "metadata", dict(self.metadata or {}))

    @property
    def ranges(self) -> tuple[ByteRange, ...]:
        return union_ranges(
            block for entry in self.entries.values() for block in entry.ranges
        )

    def for_scope(self, scope: str | None = None) -> IndexEntry:
        """Return the entry for ``scope``; ``None`` uses the only entry."""
        if scope is None:
            if len(self.entries) != 1:
                raise ValueError(
                    "scope is required when an index contains multiple scopes"
                )
            return next(iter(self.entries.values()))
        try:
            return self.entries[scope]
        except KeyError:
            return IndexEntry(())

    def ranges_for(self, scope: str | None = None) -> tuple[ByteRange, ...]:
        return self.for_scope(scope).ranges

    def missing_ranges(
        self, covered: Iterable[ByteRange], scope: str | None = None
    ) -> tuple[ByteRange, ...]:
        available = self.ranges_for(scope) if scope is not None else self.ranges
        return subtract_ranges(covered, available)

    def covers(self, ranges: Iterable[ByteRange], scope: str | None = None) -> bool:
        return not self.missing_ranges(ranges, scope=scope)

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "generation": self.generation,
            "object": self.object_name,
            "entries": {name: entry.to_dict() for name, entry in self.entries.items()},
        }
        if self.issued_at is not None:
            body["issued_at"] = self.issued_at
        if self.metadata:
            body["metadata"] = dict(self.metadata)
        return body

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "GenerationIndex":
        data = dict(value)
        if "index" in data and isinstance(data["index"], Mapping):
            data = dict(data["index"])
        generation = data.get("generation")
        object_name = data.get("object", data.get("object_name", ""))
        metadata = dict(data.get("metadata", {}))
        if "entries" in data:
            entries = data["entries"]
        elif "departments" in data:
            entries = data["departments"]
        else:
            entries = {
                data.get("department", data.get("scope", "default")): {
                    "ranges": data.get("ranges", ())
                }
            }
        return cls(
            generation=generation,
            object_name=object_name,
            entries=entries,
            issued_at=data.get("issued_at", data.get("issuedAt")),
            metadata=metadata,
        )

    @classmethod
    def from_json(cls, payload: str | bytes) -> "GenerationIndex":
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8")
        return cls.from_dict(json.loads(payload))


# ---------------------------------------------------------------------------
# Reading sources
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RangeChunk:
    """Bytes returned for one requested range."""

    range: ByteRange
    data: bytes


class RangeSource(Protocol):
    """Minimal object-generation byte-range interface used by the batch."""

    object_name: str

    async def info(self, generation: int | None = None) -> dict[str, Any]:
        ...

    async def read_ranges(
        self, generation: int | None, ranges: Sequence[ByteRange]
    ) -> list[RangeChunk]:
        ...

    async def close(self) -> None:
        ...


class InMemoryRangeSource:
    """Immutable in-memory object body, split by generation.

    ``bodies`` maps a generation to its bytes.  ``ignore_range`` models a
    server that returns the whole object for every ``Range`` request; the
    batch must refuse to accept such a response as a bounded read.  Every
    ``read_ranges`` call is recorded in ``requests`` so tests can assert the
    total number of bytes asked for.
    """

    def __init__(
        self,
        bodies: Mapping[int | str, bytes],
        object_name: str = "archive.bin",
        ignore_range: bool = False,
    ):
        self.bodies = {
            _coerce_generation(generation): bytes(body)
            for generation, body in bodies.items()
        }
        self.object_name = object_name
        self.ignore_range = ignore_range
        self.requests: list[tuple[int | None, tuple[ByteRange, ...]]] = []

    async def info(self, generation: int | None = None) -> dict[str, Any]:
        generation = _coerce_generation(generation)
        if generation is None:
            generation = max(self.bodies, default=None)
        if generation not in self.bodies:
            raise GenerationUnavailableError(
                f"generation {generation!r} of {self.object_name} is not available"
            )
        return {
            "name": self.object_name,
            "generation": generation,
            "size": len(self.bodies[generation]),
        }

    async def read_ranges(
        self, generation: int | None, ranges: Sequence[ByteRange]
    ) -> list[RangeChunk]:
        self.requests.append((generation, tuple(ranges)))
        generation = _coerce_generation(generation)
        if generation not in self.bodies:
            raise GenerationUnavailableError(
                f"generation {generation!r} of {self.object_name} is not available"
            )
        body = self.bodies[generation]
        if self.ignore_range:
            # Mimic a server that returns the complete object with HTTP 200.
            raise BoundedReadError(
                f"server ignored Range for {self.object_name}; "
                "refusing to download the whole object"
            )
        chunks = []
        for block in ranges:
            payload = body[block.start : block.end]
            if len(payload) != block.length:
                raise RangeReadError(
                    f"truncated read of {self.object_name} {block}: "
                    f"got {len(payload)} of {block.length} bytes"
                )
            chunks.append(RangeChunk(block, payload))
        return chunks

    async def close(self) -> None:
        return None


class LocalRangeSource(InMemoryRangeSource):
    """Read generations from local files named ``<generation>.bin``.

    One directory is one immutable object; the files are its generations.
    """

    def __init__(self, directory: str | os.PathLike, object_name: str = "archive.bin"):
        directory = os.fspath(directory)
        bodies = {}
        for name in os.listdir(directory):
            match = re.fullmatch(r"(\d+)\.bin", name)
            if match:
                with open(os.path.join(directory, name), "rb") as handle:
                    bodies[match.group(1)] = handle.read()
        if not bodies:
            raise FileNotFoundError(
                f"no <generation>.bin files found in {directory!r}"
            )
        super().__init__(bodies, object_name=object_name)


class GCSRangeSource:
    """Read byte ranges from one GCS object generation.

    It talks to the JSON API directly instead of going through
    :meth:`GCSFileSystem.cat_file`, because the batch must know whether the
    response was actually bounded: a proxy or emulator that ignores ``Range``
    can quietly return the whole object, and accepting that body would both
    download far more than approved and hide the fact that the read failed.

    The request is streamed.  When the status is not ``206 Partial Content``
    the body is closed immediately and never accumulated, so a server that
    answers ``200`` cannot make the client download 64 MiB.
    """

    def __init__(self, fs, path: str, generation: int | None = None):
        self.fs = fs
        self.path = path
        self.generation = _coerce_generation(generation)
        self.object_name = path
        self._bucket, self._key, _ = fs.split_path(path)

    async def info(self, generation: int | None = None) -> dict[str, Any]:
        generation = _coerce_generation(generation)
        if generation is None:
            generation = self.generation
        return await self.fs._info(self.path, generation=generation)

    def _url(self, generation: int | None) -> str:
        bucket, key, _ = self.fs.split_path(self.path)
        from urllib.parse import quote

        url = f"{self.fs._location}/storage/v1/b/{quote(bucket)}/o/{quote(key)}"
        url += "?alt=media"
        if generation is not None:
            url += f"&generation={generation}"
        return url

    async def read_ranges(
        self, generation: int | None, ranges: Sequence[ByteRange]
    ) -> list[RangeChunk]:
        generation = _coerce_generation(generation)
        if generation is None:
            generation = self.generation
        url = self._url(generation)
        chunks = []
        for block in ranges:
            headers = self.fs._get_headers({"Range": block.to_inclusive()})
            params = self.fs._get_params({})
            await self.fs._set_session()
            async with self.fs.session.get(url, headers=headers, params=params) as resp:
                status = resp.status
                actual_generation = resp.headers.get("x-goog-generation")
                if actual_generation is not None and int(actual_generation) != int(
                    generation
                ):
                    raise GenerationUnavailableError(
                        f"{self.path} returned generation {actual_generation}, "
                        f"wanted {generation}"
                    )
                if status == 416:
                    raise RangeReadError(
                        f"range {block} is not satisfiable for {self.path}"
                    )
                if status != 206:
                    # Do not read the body: a full-object 200 is exactly what
                    # the bounded read must refuse.
                    raise BoundedReadError(
                        f"server ignored Range {block.to_inclusive()} for "
                        f"{self.path} (HTTP {status}); refusing to download "
                        "the whole object"
                    )
                content = await resp.read()
            if len(content) != block.length:
                raise RangeReadError(
                    f"short bounded read for {self.path} {block}: "
                    f"got {len(content)} of {block.length} bytes"
                )
            chunks.append(RangeChunk(block, content))
        return chunks

    async def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# CSV record extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OriginalRecord:
    """A complete CSV record and the archive bytes that produced it."""

    original_id: str
    values: tuple[str, ...]
    text: str
    ranges: tuple[ByteRange, ...]

    def as_dict(self) -> dict[str, Any]:
        return {field: value for field, value in zip(self.header(), self.values)}

    @staticmethod
    def header() -> tuple[str, ...]:
        return ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_id": self.original_id,
            "text": self.text,
            "ranges": _range_text(self.ranges),
            "values": list(self.values),
        }


def _record_spans(text: str, delimiter: str, terminator: str):
    """Yield ``(start, end_excluding_terminator, fully_terminated)`` spans.

    The scan tracks CSV quoting, so a newline inside a quoted field does not
    end a record.  The returned end offset is the start of the record
    terminator, which is what a record's archive byte range should cover.
    """
    start = 0
    quoted = False
    index = 0
    terminator_length = len(terminator)
    while index < len(text):
        character = text[index]
        if character == '"':
            if quoted and index + 1 < len(text) and text[index + 1] == '"':
                index += 2
                continue
            quoted = not quoted
            index += 1
            continue
        if not quoted and text.startswith(terminator, index):
            end = index
            yield start, end, True
            index += terminator_length
            start = index
            continue
        index += 1
    if start < len(text):
        yield start, len(text), False


def block_has_gap_before(block: ByteRange, continuation_starts) -> bool:
    return block.start in set(continuation_starts)


def _contiguous_segments(
    data: bytes, ranges: Sequence[ByteRange]
) -> list[tuple[bytes, tuple[ByteRange, ...]]]:
    """Slice concatenated ``data`` into runs of adjacent archive ranges."""
    blocks = union_ranges(ranges)
    segments = []
    offset = 0
    run: list[ByteRange] = []
    run_start = 0
    for block in blocks:
        if run and run[-1].end != block.start:
            segments.append((data[run_start:offset], tuple(run)))
            run = []
            run_start = offset
        if not run:
            run_start = offset
        run.append(block)
        offset += block.length
    if run:
        segments.append((data[run_start:offset], tuple(run)))
    return segments


def parse_csv_records(
    data: bytes,
    ranges: Sequence[ByteRange],
    csv_options: Mapping[str, Any] | None = None,
    id_column: str | int | None = None,
) -> list[OriginalRecord]:
    """Parse complete CSV records from bytes assembled out of ``ranges``.

    Only records enclosed by record terminators are returned.  In particular,
    when a transfer stops in the middle of a record, the trailing fragment is
    not a record; it becomes confirmable only after the next approved range
    supplies the rest of it.  Quoted fields may contain the terminator.

    ``ranges`` are archive intervals in ascending order.  Records may bridge
    two *contiguous* ranges (``first.end == second.start``) but never a gap:
    bytes inside a gap belong to another index entry, and joining across it
    would fabricate records from unrelated departments.  Each contiguous run
    is therefore parsed on its own.

    The returned ``ranges`` identify the archive bytes that make up the full
    record, so overlapping submissions can tell whether they are claiming the
    same original bytes.
    """
    options = dict(csv_options or {})
    encoding = options.get("encoding", "utf-8")
    delimiter = options.get("delimiter", ",")
    header_required = options.get("header", options.get("header_required", False))
    record_separator = options.get("recordSeparator", "\n")
    if not record_separator:
        record_separator = "\n"

    blocks = union_ranges(ranges)
    segments = _contiguous_segments(data, blocks)
    if not segments:
        return []

    # A segment that does not start at byte 0 may begin in the middle of a
    # record.  Likewise, a segment that does not end at the object's end may
    # stop in the middle of one.  Use context supplied by the caller to know
    # which edge fragments are safe to accept.
    starts_at_object = blocks[0].start == 0
    ends_at_object = options.get("complete_through_end", False)
    continuation_starts = set(options.get("continuation_starts", ()))
    # A range that begins immediately after another approved range which was
    # not included is a continuation of that predecessor when the predecessor
    # was itself contiguous with it.  The caller passes that context.

    header: tuple[str, ...] = ()
    # The header lives at the start of the object.  If this read does not begin
    # there, no header was transferred: do not consume a data record in its
    # place just to satisfy ``header_required``.
    header_available = header_required and blocks[0].start == 0
    header_dropped = not header_available
    parsed = []
    first_record = True
    for position, (payload, segment_ranges) in enumerate(segments):
        text = payload.decode(encoding)
        spans = list(_record_spans(text, delimiter, record_separator))
        if not spans:
            continue
        segment_starts_at_object = position == 0 and starts_at_object
        segment_ends_at_object = position == len(segments) - 1 and ends_at_object
        # Only the final segment can legitimately end mid-record at the object
        # end.  A non-final segment is followed by a gap, so its last record
        # must be terminated inside the segment itself.
        for index, (start, end, terminated) in enumerate(spans):
            first = index == 0
            last = index == len(spans) - 1
            # At the leading edge of a segment that does not start at object
            # byte 0, the bytes before the first terminator may be the tail of
            # a record that began in another department's range.  There is no
            # way to prove that tail is a whole record, so drop it.
            if first and not segment_starts_at_object and block_has_gap_before(
                segment_ranges[0], continuation_starts
            ):
                # The segment starts at a range that immediately follows an
                # approved predecessor this submission did not read.  Its first
                # span is the tail of a record that crossed that boundary.
                continue
            # The final fragment of a segment has no terminator.  It is a
            # complete record only when the segment reaches the object's end;
            # otherwise the transfer stopped in the middle of the record.
            if last and not terminated and not segment_ends_at_object:
                continue
            raw = text[start:end]
            if raw.endswith("\r") and record_separator == "\n":
                raw = raw[:-1]
                end -= 1
            if not raw and not options.get("keep_blank", False):
                continue
            if first_record:
                first_record = False
                if header_available and not header_dropped:
                    header = tuple(next(csv.reader([raw], delimiter=delimiter)))
                    header_dropped = True
                    continue
            parsed.append(
                (
                    raw,
                    tuple(next(csv.reader([raw], delimiter=delimiter))),
                    ranges_for_offsets(segment_ranges, start, end),
                )
            )
    if header_available and not header_dropped:
        return []

    output = []
    for raw, row, record_ranges in parsed:
        if id_column is None:
            column = options.get("id_column", 0)
        else:
            column = id_column
        if isinstance(column, str):
            try:
                column = header.index(column)
            except ValueError:
                column = -1
        original_id = row[column] if 0 <= column < len(row) else ""
        output.append(
            OriginalRecord(
                original_id=original_id,
                values=tuple(row),
                text=raw,
                ranges=record_ranges,
            )
        )
    return output


def ranges_for_offsets(
    ranges: Sequence[ByteRange], start: int, end: int
) -> tuple[ByteRange, ...]:
    """Map offsets in a concatenation of ``ranges`` back to archive ranges."""
    touches = []
    consumed = 0
    for block in ranges:
        piece_start = consumed
        piece_end = consumed + block.length
        local_start = max(start, piece_start)
        local_end = min(end, piece_end)
        if local_start < local_end:
            touches.append(
                ByteRange(
                    block.start + (local_start - piece_start),
                    block.start + (local_end - piece_start),
                )
            )
        consumed = piece_end
    return union_ranges(touches)


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubmissionReceipt:
    """What one submission actually read and what remains unresolved."""

    submission_id: str
    object_name: str
    requested_generation: int | None
    status: str
    index_generation: int | None = None
    body_generation: int | None = None
    confirmed_ranges: tuple[ByteRange, ...] = ()
    read_ranges: tuple[ByteRange, ...] = ()
    missing_ranges: tuple[ByteRange, ...] = ()
    confirmed_record_ids: tuple[str, ...] = ()
    record_count: int = 0
    scope: str | None = None
    reason: str | None = None
    note: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.status == COMPLETE

    @property
    def needs_followup(self) -> bool:
        return self.status in {PENDING, PARTIAL}

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "submission_id": self.submission_id,
            "object": self.object_name,
            "status": self.status,
            "requested_generation": self.requested_generation,
            "read_generation": self.body_generation,
            "index_generation": self.index_generation,
            "confirmed_ranges": _range_payload(self.confirmed_ranges),
            "read_ranges": _range_payload(self.read_ranges),
            "missing_ranges": _range_payload(self.missing_ranges),
            "confirmed_record_ids": list(self.confirmed_record_ids),
            "record_count": self.record_count,
        }
        if self.scope is not None:
            body["scope"] = self.scope
        if self.reason is not None:
            body["reason"] = self.reason
        if self.note is not None:
            body["note"] = self.note
        if self.metadata:
            body["metadata"] = dict(self.metadata)
        return body

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SubmissionReceipt":
        return cls(
            submission_id=value["submission_id"],
            object_name=value.get("object", ""),
            requested_generation=_coerce_generation(
                value.get("requested_generation", value.get("generation"))
            ),
            status=value.get("status", PENDING),
            index_generation=_coerce_generation(value.get("index_generation")),
            body_generation=_coerce_generation(value.get("read_generation")),
            confirmed_ranges=as_ranges(value.get("confirmed_ranges", ())),
            read_ranges=as_ranges(value.get("read_ranges", ())),
            missing_ranges=as_ranges(value.get("missing_ranges", ())),
            confirmed_record_ids=tuple(value.get("confirmed_record_ids", ())),
            record_count=int(value.get("record_count", 0)),
            scope=value.get("scope"),
            reason=value.get("reason"),
            note=value.get("note"),
            metadata=value.get("metadata", {}),
        )


def render_receipts(
    receipts: Iterable[SubmissionReceipt],
    message: str | None = None,
    source_format: str = "archive-orders/v1",
) -> dict[str, Any]:
    """Build the durable receipt document for a whole batch."""
    receipts = list(receipts)
    unresolved = [
        receipt.submission_id for receipt in receipts if receipt.needs_followup
    ]
    generations = sorted(
        {
            receipt.body_generation
            for receipt in receipts
            if receipt.body_generation is not None
        }
    )
    objects: dict[str, Any] = {}
    for receipt in receipts:
        objects.setdefault(
            receipt.object_name,
            {
                "read_generations": [],
                "index_generations": [],
                "confirmed_ranges": [],
                "unresolved": [],
            },
        )
        record = objects[receipt.object_name]
        if (
            receipt.body_generation is not None
            and receipt.body_generation not in record["read_generations"]
        ):
            record["read_generations"].append(receipt.body_generation)
        if (
            receipt.index_generation is not None
            and receipt.index_generation not in record["index_generations"]
        ):
            record["index_generations"].append(receipt.index_generation)
        for block in receipt.confirmed_ranges:
            if block.to_dict() not in record["confirmed_ranges"]:
                record["confirmed_ranges"].append(block.to_dict())
        if receipt.needs_followup:
            record["unresolved"].append(receipt.submission_id)

    body: dict[str, Any] = {
        "source": source_format,
        "generation": generations[0] if len(generations) == 1 else generations,
        "objects": objects,
        "receipts": [receipt.to_dict() for receipt in receipts],
        "unresolved": unresolved,
    }
    if message is not None:
        body["message"] = message
    return body


# ---------------------------------------------------------------------------
# Paging / cursor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PageCursor:
    """Position in the original-record order of one issuance.

    ``next_record_index`` is authoritative: a later round re-reads and
    re-parses the same bounded ranges, then skips that many of *this
    submission's* records.  ``next_range`` is recorded for diagnostics and for
    callers that page by byte position; it is the first byte of the first
    record not yet delivered.
    """

    object_name: str
    generation: int | None
    next_range: ByteRange | None = None
    next_record_index: int = 0
    completed_ranges: tuple[ByteRange, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "object": self.object_name,
            "generation": self.generation,
            "next_range": (
                [self.next_range.start, self.next_range.end]
                if self.next_range
                else None
            ),
            "next_record_index": self.next_record_index,
            "completed_ranges": _range_payload(self.completed_ranges),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PageCursor":
        next_range = value.get("next_range")
        return cls(
            object_name=value.get("object", ""),
            generation=_coerce_generation(value.get("generation")),
            next_range=ByteRange.from_value(next_range) if next_range else None,
            next_record_index=int(value.get("next_record_index", 0)),
            completed_ranges=as_ranges(value.get("completed_ranges", ())),
        )


def _overlaps(a: Iterable[ByteRange], b: Iterable[ByteRange]) -> bool:
    for left in a:
        for right in b:
            if left.intersects(right):
                return True
    return False


# ---------------------------------------------------------------------------
# Submission and order documents
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Submission:
    """One department's request against one archive generation."""

    submission_id: str
    object_name: str
    generation: int
    scope: str | None = None
    ranges: tuple[ByteRange, ...] | None = None
    original_ids: tuple[str, ...] | None = None
    csv_options: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "generation", _coerce_generation(self.generation))
        if self.generation is None:
            raise ValueError("submission must name an object generation")
        object.__setattr__(
            self, "ranges", as_ranges(self.ranges) if self.ranges else None
        )
        object.__setattr__(
            self,
            "original_ids",
            tuple(self.original_ids) if self.original_ids is not None else None,
        )
        object.__setattr__(self, "csv_options", dict(self.csv_options or {}))

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Submission":
        return cls(
            submission_id=str(value.get("submission_id", value.get("id", ""))),
            object_name=value.get("object", value.get("object_name", "")),
            generation=value.get("generation"),
            scope=value.get("scope", value.get("department")),
            ranges=value.get("ranges"),
            original_ids=value.get("original_ids", value.get("ids")),
            csv_options=value.get("csv_options", value.get("csvOptions", {})),
        )


@dataclass(frozen=True)
class ArchiveOrder:
    """One of several issuances that may be processed in the same round.

    ``delivery`` selects the output order:

    * ``"record"`` keeps the archive's original record order;
    * ``"handover"`` follows ``original_ids`` exactly as the handover sheet
      lists them.

    ``claim`` identifies the shared allocation pool.  Two orders with the same
    object generation and the same claim may confirm the same original record,
    but must not each claim the same archive byte range: the finalised order
    takes precedence, otherwise the order created first does.
    """

    order_id: str
    submission: Submission
    delivery: str = "record"
    original_ids: tuple[str, ...] | None = None
    claim: str | None = None
    created_at: str = ""
    identity: str = ""

    def __post_init__(self):
        if self.delivery not in {"record", "handover"}:
            raise ValueError(f"unsupported delivery order: {self.delivery!r}")
        if self.delivery == "handover":
            ids = self.original_ids
            if ids is None:
                ids = self.submission.original_ids
            if not ids:
                raise ValueError(
                    "handover delivery requires an explicit original_ids list"
                )
            object.__setattr__(self, "original_ids", tuple(ids))
        elif self.original_ids is not None:
            object.__setattr__(self, "original_ids", tuple(self.original_ids))
        if self.claim is None:
            object.__setattr__(
                self,
                "claim",
                f"{self.submission.object_name}#{self.submission.generation}",
            )
        if not self.identity:
            object.__setattr__(self, "identity", self.order_id)

    def to_dict(self) -> dict[str, Any]:
        submission: dict[str, Any] = {
            "submission_id": self.submission.submission_id,
            "object": self.submission.object_name,
            "generation": self.submission.generation,
            "scope": self.submission.scope,
            "csv_options": dict(self.submission.csv_options),
        }
        if self.submission.ranges is not None:
            submission["ranges"] = _range_payload(self.submission.ranges)
        if self.submission.original_ids is not None:
            submission["original_ids"] = list(self.submission.original_ids)
        body = {
            "order_id": self.order_id,
            "submission": submission,
            "delivery": self.delivery,
            "claim": self.claim,
            "created_at": self.created_at,
        }
        if self.original_ids is not None:
            body["original_ids"] = list(self.original_ids)
        if self.identity:
            body["identity"] = self.identity
        return body

    def reissue(self, **changes) -> "ArchiveOrder":
        """Return a new order document with the same issuance fields.

        Reopening a batch means re-reading the issuance documents, not
        reconstructing them from the receipt.  Keeping this method literal
        makes that round-trip explicit.
        """
        value = self.to_dict()
        value.update(changes)
        return ArchiveOrder.from_dict(value)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ArchiveOrder":
        submission_value = value.get("submission")
        if submission_value is None:
            submission_value = {
                "submission_id": value.get("submission_id", value.get("order_id", "")),
                "object": value.get("object", value.get("object_name", "")),
                "generation": value.get("generation"),
                "scope": value.get("scope", value.get("department")),
                "ranges": value.get("ranges"),
                "original_ids": value.get("original_ids"),
                "csv_options": value.get("csv_options", value.get("csvOptions", {})),
            }
        return cls(
            order_id=str(value.get("order_id", value.get("id", ""))),
            submission=Submission.from_dict(submission_value),
            delivery=value.get("delivery", value.get("order", "record")),
            original_ids=value.get("original_ids", value.get("handover")),
            claim=value.get("claim"),
            created_at=value.get("created_at", ""),
            identity=value.get("identity", ""),
        )


# ---------------------------------------------------------------------------
# Batch engine
# ---------------------------------------------------------------------------


class ArchiveBatch:
    """Coordinate generation-bound reads and durable receipts for a round.

    Parameters
    ----------
    source:
        A :class:`RangeSource` (for example :class:`InMemoryRangeSource` or
        :class:`GCSRangeSource`).
    index:
        The index that was *actually received* for this round, or ``None``
        when the index has not arrived yet.  An index for another generation
        is still stored, so the receipt can name it, but submissions bound to
        the new generation stay pending until a matching index arrives.
    byte_budget:
        Maximum number of archive bytes the whole batch may ask for.  The
        default keeps a department-sized read well below a whole 64 MiB body;
        a read that would exceed it is not started.
    """

    def __init__(
        self,
        source: RangeSource,
        index: GenerationIndex | None = None,
        byte_budget: int = 32 * 1024,
        csv_options: Mapping[str, Any] | None = None,
        id_column: str | int | None = None,
        indexes: Mapping[Any, GenerationIndex] | None = None,
    ):
        if byte_budget <= 0:
            raise ValueError("byte_budget must be positive")
        self.source = source
        self.index = index
        self.byte_budget = int(byte_budget)
        self.csv_options = dict(csv_options or {})
        self.id_column = id_column
        self.bytes_requested = 0
        self._indexes: dict[Any, GenerationIndex] = {}
        if index is not None:
            self._indexes[self._object_key(index.object_name)] = index
        for extra in (indexes or {}).values():
            self._indexes[self._object_key(extra.object_name)] = extra
        self._receipts: dict[str, SubmissionReceipt] = {}
        self._records: dict[str, list[OriginalRecord]] = {}
        self._claims: dict[
            tuple[str, int, str], list[tuple[str, tuple[ByteRange, ...]]]
        ] = {}

    # -- index ---------------------------------------------------------

    @staticmethod
    def _object_key(object_name: str) -> str:
        # Local sources may not know (or share) the GCS object name; the
        # empty name is the natural key for "the one object".
        return object_name or ""

    def index_for(self, object_name: str) -> GenerationIndex | None:
        key = self._object_key(object_name)
        if key in self._indexes:
            return self._indexes[key]
        # An unnamed index (as produced by a local source) may stand in for a
        # submission that names an object only when it is the sole index.  A
        # named index for a different object must never supply this object's
        # ranges: that is how one department ends up reading another's bytes.
        if "" in self._indexes:
            unnamed = self._indexes[""]
            named = [value for name, value in self._indexes.items() if name]
            if not named:
                return unnamed
        return None

    @property
    def index_generation(self) -> int | None:
        return None if self.index is None else self.index.generation

    def attach_index(
        self, index: GenerationIndex | None, object_name: str | None = None
    ) -> None:
        """Record the index that arrived for this round."""
        if object_name is None:
            object_name = index.object_name if index is not None else ""
        self._indexes[self._object_key(object_name)] = index
        if self.index is None or self._object_key(
            self.index.object_name
        ) == self._object_key(object_name):
            self.index = index

    def _resolve_entry(
        self, submission: Submission, index: GenerationIndex | None
    ) -> IndexEntry | None:
        if index is None:
            return None
        if index.generation != submission.generation:
            return None
        return index.for_scope(submission.scope)

    def _requested_ranges(
        self, submission: Submission, entry: IndexEntry
    ) -> tuple[ByteRange, ...]:
        requested = entry.ranges
        if submission.ranges is not None:
            requested = union_ranges(submission.ranges)
            outside = subtract_ranges(requested, entry.ranges)
            if outside:
                raise ValueError(
                    f"{submission.submission_id} asks for bytes outside the "
                    f"approved ranges: {outside}"
                )
        return requested

    def _pending_receipt(
        self,
        submission: Submission,
        reason: str,
        note: str,
        missing: Sequence[ByteRange] = (),
        index_generation: int | None = None,
    ) -> SubmissionReceipt:
        return SubmissionReceipt(
            submission_id=submission.submission_id,
            object_name=submission.object_name,
            requested_generation=submission.generation,
            status=PENDING,
            index_generation=index_generation,
            body_generation=None,
            confirmed_ranges=(),
            missing_ranges=tuple(missing),
            scope=submission.scope,
            reason=reason,
            note=note,
        )

    # -- reads ---------------------------------------------------------

    def _check_budget(self, ranges: Sequence[ByteRange]) -> None:
        requested = sum(block.length for block in ranges)
        if self.bytes_requested + requested > self.byte_budget:
            raise RangeReadError(
                f"read of {requested} bytes would exceed the "
                f"{self.byte_budget}-byte batch budget"
            )

    async def _read(
        self, generation: int, ranges: Sequence[ByteRange]
    ) -> tuple[bytes, tuple[ByteRange, ...]]:
        wanted = union_ranges(ranges)
        if not wanted:
            return b"", ()
        self._check_budget(wanted)
        self.bytes_requested += sum(block.length for block in wanted)
        chunks = await self.source.read_ranges(generation, wanted)
        for chunk in chunks:
            if len(chunk.data) != chunk.range.length:
                raise RangeReadError(
                    f"short read for {chunk.range}: got {len(chunk.data)} bytes"
                )
        data = b"".join(chunk.data for chunk in chunks)
        return data, tuple(chunk.range for chunk in chunks)

    async def _read_indexed(
        self,
        submission: Submission,
        entry: IndexEntry,
        index: GenerationIndex,
    ) -> SubmissionReceipt:
        index_generation = index.generation
        if submission.original_ids:
            # The handover list names records, not bytes; read the department's
            # whole approved block and select records afterwards.
            ranges = entry.ranges
        else:
            ranges = self._requested_ranges(submission, entry)
        if not ranges:
            return SubmissionReceipt(
                submission_id=submission.submission_id,
                object_name=submission.object_name,
                requested_generation=submission.generation,
                status=COMPLETE,
                index_generation=index_generation,
                body_generation=submission.generation,
                confirmed_ranges=(),
                missing_ranges=(),
                scope=submission.scope,
                reason=REASON_NO_RECORDS,
                note="index covers no bytes for this scope",
            )
        try:
            data, read_ranges = await self._read(submission.generation, ranges)
        except BoundedReadError as error:
            return SubmissionReceipt(
                submission_id=submission.submission_id,
                object_name=submission.object_name,
                requested_generation=submission.generation,
                status=FAILED,
                index_generation=index_generation,
                body_generation=None,
                missing_ranges=tuple(ranges),
                scope=submission.scope,
                reason=REASON_BOUNDED_READ_FAILED,
                note=str(error),
            )
        except GenerationUnavailableError as error:
            return SubmissionReceipt(
                submission_id=submission.submission_id,
                object_name=submission.object_name,
                requested_generation=submission.generation,
                status=PENDING,
                index_generation=index_generation,
                body_generation=None,
                missing_ranges=tuple(ranges),
                scope=submission.scope,
                reason=REASON_BODY_MISSING,
                note=str(error),
            )
        except RangeReadError as error:
            bounded = isinstance(error, BoundedReadError) or "ignored Range" in str(
                error
            )
            return SubmissionReceipt(
                submission_id=submission.submission_id,
                object_name=submission.object_name,
                requested_generation=submission.generation,
                status=FAILED,
                index_generation=index_generation,
                body_generation=submission.generation,
                missing_ranges=tuple(ranges),
                scope=submission.scope,
                reason=(
                    REASON_BOUNDED_READ_FAILED if bounded else REASON_RANGE_UNAVAILABLE
                ),
                note=str(error),
            )

        options = dict(self.csv_options)
        options.update(submission.csv_options)
        # If the index says a requested range starts immediately after an
        # approved predecessor that this submission did *not* include, the
        # bytes at the start of that range may be the tail of a record owned by
        # the predecessor.  Do not treat such a tail as a whole record.
        continuation_starts = []
        for block in read_ranges:
            for other in index.ranges:
                if other.end == block.start and other not in read_ranges:
                    continuation_starts.append(block.start)
                    break
        if continuation_starts:
            options.setdefault("continuation_starts", tuple(continuation_starts))
        # "Complete through the end" means the archive body itself ends here,
        # not merely that this department's index ends here: a department's
        # last approved byte can sit in the middle of a record owned by another
        # department.  The source can tell us the real object size.
        try:
            info = await self.source.info(submission.generation)
        except GenerationUnavailableError:
            info = {}
        except TypeError:
            # Sources written against the original one-argument protocol.
            info = await self.source.info()
        object_size = info.get("size")
        if object_size is not None and read_ranges:
            if max(item.end for item in read_ranges) == int(object_size):
                options.setdefault("complete_through_end", True)
        records = parse_csv_records(
            data, read_ranges, options, id_column=self.id_column
        )
        if submission.original_ids is not None:
            order = {
                original_id: position
                for position, original_id in enumerate(submission.original_ids)
            }
            records = [record for record in records if record.original_id in order]
            records.sort(key=lambda record: order[record.original_id])
            seen = {record.original_id for record in records}
            missing_ids = [
                item for item in submission.original_ids if item not in seen
            ]
        else:
            missing_ids = []
        self._records[submission.submission_id] = records

        if missing_ids:
            return SubmissionReceipt(
                submission_id=submission.submission_id,
                object_name=submission.object_name,
                requested_generation=submission.generation,
                status=PENDING,
                index_generation=index_generation,
                body_generation=submission.generation,
                confirmed_ranges=union_ranges(read_ranges),
                missing_ranges=tuple(ranges),
                confirmed_record_ids=tuple(
                    record.original_id for record in records
                ),
                record_count=len(records),
                scope=submission.scope,
                reason=REASON_MISSING_ORIGINAL_IDS,
                note=f"handover records not yet readable: {missing_ids}",
            )

        return SubmissionReceipt(
            submission_id=submission.submission_id,
            object_name=submission.object_name,
            requested_generation=submission.generation,
            status=COMPLETE,
            index_generation=index_generation,
            body_generation=submission.generation,
            confirmed_ranges=union_ranges(read_ranges),
            missing_ranges=(),
            confirmed_record_ids=tuple(record.original_id for record in records),
            record_count=len(records),
            scope=submission.scope,
            reason=None if records else REASON_NO_RECORDS,
        )

    # -- public API ----------------------------------------------------

    async def submit(self, submission: Submission) -> SubmissionReceipt:
        """Process one submission and return its receipt."""
        if isinstance(submission, Mapping):
            submission = Submission.from_dict(submission)
        if not submission.submission_id:
            raise ValueError("submission_id is required")
        index = self.index_for(submission.object_name)
        if index is None:
            receipt = self._pending_receipt(
                submission,
                REASON_INDEX_MISSING,
                "no index has arrived for this round; result is pending",
            )
        elif index.generation != submission.generation:
            receipt = self._pending_receipt(
                submission,
                REASON_INDEX_GENERATION_MISMATCH,
                f"received index is generation {index.generation}, "
                f"submission requires generation {submission.generation}; "
                "result is pending until a matching index arrives",
                index_generation=index.generation,
            )
        else:
            try:
                entry = self._resolve_entry(submission, index)
                assert entry is not None
                receipt = await self._read_indexed(submission, entry, index)
            except ValueError as error:
                receipt = SubmissionReceipt(
                    submission_id=submission.submission_id,
                    object_name=submission.object_name,
                    requested_generation=submission.generation,
                    status=FAILED,
                    index_generation=index.generation,
                    body_generation=None,
                    scope=submission.scope,
                    reason=REASON_INVALID_SUBMISSION,
                    note=str(error),
                )
        self._receipts[submission.submission_id] = receipt
        return receipt

    async def submit_many(
        self, submissions: Iterable[Submission | Mapping[str, Any]]
    ) -> list[SubmissionReceipt]:
        return [await self.submit(submission) for submission in submissions]

    async def submit_order(
        self,
        order: ArchiveOrder,
        cursor: PageCursor | None = None,
        max_records: int | None = None,
    ) -> tuple[list[OriginalRecord], SubmissionReceipt]:
        """Process one order, optionally continuing from ``cursor``.

        ``max_records`` bounds how many complete records are returned; when the
        bound is reached, the returned receipt has status ``partial`` and its
        ``metadata["cursor"]`` lets a later round continue at exactly the same
        record and byte position.
        """
        if isinstance(order, Mapping):
            order = ArchiveOrder.from_dict(order)
        submission = order.submission
        receipt = await self.submit(submission)
        if receipt.status == FAILED or (
            receipt.status == PENDING and not receipt.confirmed_record_ids
        ):
            return [], receipt
        records = list(self._records.get(submission.submission_id, ()))
        # The cursor is relative to this order's own record stream: each round
        # re-reads and re-parses the same source, so the index always counts
        # from the beginning of this submission's records, not a global one.
        if (
            cursor is not None
            and cursor.object_name
            and cursor.object_name != submission.object_name
        ):
            raise ValueError("cursor belongs to a different archive object")
        offset = cursor.next_record_index if cursor is not None else 0
        records = records[offset:]
        records = self._apply_claims(order, records)
        if order.delivery == "handover":
            order_map = {
                original_id: position
                for position, original_id in enumerate(order.original_ids or ())
            }
            records.sort(
                key=lambda record: order_map.get(record.original_id, len(order_map))
            )
        else:
            records.sort(key=lambda record: (record.ranges, record.original_id))

        if max_records is not None and len(records) > max_records:
            consumed = records[:max_records]
            remaining = records[max_records:]
            metadata = dict(receipt.metadata)
            metadata["cursor"] = PageCursor(
                object_name=submission.object_name,
                generation=submission.generation,
                next_range=(
                    remaining[0].ranges[0]
                    if remaining and remaining[0].ranges
                    else None
                ),
                next_record_index=offset + len(consumed),
                completed_ranges=receipt.confirmed_ranges,
            ).to_dict()
            metadata["delivered_record_ids"] = [
                record.original_id for record in consumed
            ]
            receipt = replace(
                receipt,
                status=PARTIAL,
                note=(
                    f"stopped after {len(consumed)} records; "
                    f"{len(remaining)} remain for the next round"
                ),
                metadata=metadata,
            )
            records = consumed
        else:
            metadata = dict(receipt.metadata)
            metadata["delivered_record_ids"] = [
                record.original_id for record in records
            ]
            receipt = replace(receipt, metadata=metadata)
        self._receipts[submission.submission_id] = receipt
        return records, receipt

    def _apply_claims(
        self, order: ArchiveOrder, records: list[OriginalRecord]
    ) -> list[OriginalRecord]:
        """Before finalisation, do not let two orders claim the same bytes."""
        if order.claim is None:
            return records
        key = (order.submission.object_name, order.submission.generation, order.claim)
        existing = self._claims.get(key, [])
        kept = []
        for record in records:
            # A later page of the *same* order must be allowed to continue;
            # only a different order's claim blocks these bytes.
            if any(
                owner != order.identity and _overlaps(record.ranges, claimed)
                for owner, claimed in existing
            ):
                continue
            kept.append(record)
        self._claims[key] = existing + [
            (order.identity, record.ranges) for record in kept
        ]
        return kept

    def receipts(self) -> list[SubmissionReceipt]:
        return list(self._receipts.values())

    def document(self, message: str | None = None) -> dict[str, Any]:
        return render_receipts(self.receipts(), message=message)
