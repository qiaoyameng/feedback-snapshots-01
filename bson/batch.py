# Copyright 2025-present MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tools for auditing streams and batches of BSON documents.

The regular decoding helpers in :mod:`bson` treat a buffer of concatenated
BSON documents as an all-or-nothing input: a single truncated or malformed
document loses the position information of every document around it. The
classes in this module frame a BSON stream into :class:`BSONBatchRecord`
objects that remember the service batch, the byte offset, and the size of
each document, so quality-control pipelines can:

- confirm documents against the physical batch they arrived in, even when
  a later batch resubmits the same logical document,
- tell a physically truncated batch tail
  (:class:`~bson.errors.TruncatedBSONStream`) apart from a complete
  document rejected for business reasons
  (:class:`~bson.errors.InvalidBSONDocument`), and
- decode only the records under inspection instead of re-consuming whole
  batches, with bounded read amplification and a 64 MiB ceiling on the
  extra memory used while streaming a batch from disk.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from bson.errors import InvalidBSON, InvalidBSONDocument, TruncatedBSONStream

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from os import PathLike

    from bson.codec_options import CodecOptions

# The minimum BSON document is a 4-byte size prefix plus a terminator byte.
_MIN_DOCUMENT_SIZE = 5
# Upper bound on the extra buffer held while streaming a batch from disk.
MAX_WINDOW_BYTES = 64 * 1024 * 1024


def _codec_options(codec_options: CodecOptions[Any] | None) -> CodecOptions[Any]:
    # Imported lazily to avoid a circular import with the bson package.
    from bson import _CODEC_OPTIONS_TYPE_ERROR
    from bson.codec_options import DEFAULT_CODEC_OPTIONS, CodecOptions

    if codec_options is None:
        return DEFAULT_CODEC_OPTIONS
    if not isinstance(codec_options, CodecOptions):
        raise _CODEC_OPTIONS_TYPE_ERROR
    return codec_options


class BSONBatchRecord:
    """One framed BSON document inside a :class:`BSONBatch`.

    A record is a lightweight pointer into a batch buffer: it stores
    offsets rather than decoded contents. Documents are decoded on demand
    through :meth:`decode`, :meth:`get`, or mapping-style access, so
    inspecting a handful of records never decodes the surrounding
    documents.

    .. versionadded:: 4.20.2
    """

    __slots__ = (
        "_codec_options",
        "_data",
        "_decoded",
        "_index",
        "_offset",
        "_size",
        "_start",
        "_view",
    )

    def __init__(
        self,
        data: Any,
        view: memoryview,
        start: int,
        size: int,
        index: int,
        codec_options: CodecOptions[Any],
        stream_offset: int | None = None,
    ) -> None:
        self._data = data
        self._view = view
        self._start = start
        self._size = size
        self._index = index
        self._offset = start if stream_offset is None else stream_offset
        self._codec_options = codec_options
        self._decoded: Mapping[str, Any] | None = None

    @property
    def index(self) -> int:
        """The zero-based position of this record within its service batch."""
        return self._index

    @property
    def offset(self) -> int:
        """The byte offset at which this document starts in the stream."""
        return self._offset

    @property
    def size(self) -> int:
        """The framed size in bytes of this document."""
        return self._size

    @property
    def raw(self) -> bytes | memoryview:
        """The raw BSON bytes spanning this record.

        Returns a read-only :class:`memoryview` slice when the batch buffer
        is immutable and the document is large; otherwise returns
        :class:`bytes`.
        """
        # Imported lazily to avoid a circular import with the bson package.
        from bson import _raw_slice

        return _raw_slice(
            self._data, self._view, self._start, self._start + self._size - 1, self._size
        )

    def decode(self) -> Mapping[str, Any]:
        """Decode the record into the batch's ``document_class``.

        The result is cached on the record. Raises
        :class:`~bson.errors.InvalidBSONDocument` if the framed document is
        structurally complete but cannot be decoded.
        """
        if self._decoded is None:
            from bson import _bson_to_dict

            try:
                self._decoded = _bson_to_dict(self.raw, self._codec_options)
            except InvalidBSONDocument:
                raise
            except InvalidBSON as exc:
                raise InvalidBSONDocument(str(exc), self) from exc
        return self._decoded

    def _find_field(self, field: str) -> Any:
        if self._decoded is not None:
            return self._decoded[field]
        from bson import _element_to_dict, _raw_as_bytes

        # The C decoder's element helper requires bytes, so work within the
        # record's own span with positions relative to that span.
        span = _raw_as_bytes(self.raw)
        position = 4
        eoo = len(span) - 1
        try:
            while position < eoo:
                key, value, position = _element_to_dict(
                    span, memoryview(span), position, eoo, self._codec_options
                )
                if key == field:
                    return value
        except InvalidBSONDocument:
            raise
        except InvalidBSON as exc:
            raise InvalidBSONDocument(str(exc), self) from exc
        raise KeyError(field)

    def get(self, field: str, default: Any = None) -> Any:
        """Decode and return one top-level field without decoding the rest.

        Only the elements up to and including ``field`` are inspected.
        Returns ``default`` when the field is absent. Raises
        :class:`~bson.errors.InvalidBSONDocument` if the contents cannot be
        decoded.
        """
        try:
            return self._find_field(field)
        except KeyError:
            return default

    def __getitem__(self, field: str) -> Any:
        return self._find_field(field)

    def __contains__(self, field: object) -> bool:
        try:
            self._find_field(field)  # type: ignore[arg-type]
        except KeyError:
            return False
        return True

    def __repr__(self) -> str:
        return f"BSONBatchRecord(index={self._index}, offset={self._offset}, size={self._size})"


def _frame_or_truncate(
    data: Any,
    view: memoryview,
    codec_options: CodecOptions[Any],
    *,
    stream_offset: int = 0,
    start_index: int = 0,
    record_filter: Callable[[BSONBatchRecord], bool] | None = None,
    read_counter: Callable[[int], None] | None = None,
) -> tuple[list[BSONBatchRecord], int, int]:
    """Frame complete documents in a buffer.

    Returns the framed records, the position of the first unconsumed byte,
    and the frame index the next document would receive. A buffer ending
    inside a declared document reports the complete prefix as records and
    the partial tail as the unconsumed position; the caller decides
    whether more data is expected.
    """
    from bson import _UNPACK_INT_FROM

    data_len = len(data)
    position = 0
    index = start_index
    records: list[BSONBatchRecord] = []
    while position < data_len:
        remaining = data_len - position
        if remaining < _MIN_DOCUMENT_SIZE:
            return records, position, index
        obj_size = _UNPACK_INT_FROM(data, position)[0]
        if obj_size < _MIN_DOCUMENT_SIZE:
            raise InvalidBSON("invalid message size")
        if remaining < obj_size:
            return records, position, index
        eoo = position + obj_size - 1
        if data[eoo] != 0:
            raise InvalidBSON("bad eoo")
        if read_counter is not None:
            read_counter(_MIN_DOCUMENT_SIZE)
        record = BSONBatchRecord(
            data, view, position, obj_size, index, codec_options, stream_offset + position
        )
        if record_filter is None or record_filter(record):
            records.append(record)
        position += obj_size
        index += 1
    return records, position, index


def scan_bson_stream(
    data: Any,
    codec_options: CodecOptions[Any] | None = None,
    record_filter: Callable[[BSONBatchRecord], bool] | None = None,
) -> Iterator[BSONBatchRecord]:
    """Frame a buffer of concatenated BSON documents into records.

    Framing only reads each document's size prefix and terminator, so the
    generator yields without decoding document contents. Content decoding
    happens lazily on the yielded records.

    :param data: a bytes-like object of concatenated BSON documents.
    :param codec_options: an optional :class:`~bson.codec_options.CodecOptions`.
    :param record_filter: an optional predicate that receives each framed
        record; only records for which it returns true are yielded. The
        filter may decode fields, in which case a corrupt document raises
        :class:`~bson.errors.InvalidBSONDocument`.

    Raises :class:`~bson.errors.TruncatedBSONStream` when the buffer ends
    inside a declared document and :class:`~bson.errors.InvalidBSON` when
    the framing itself is corrupt.
    """
    from bson import get_data_and_view

    opts = _codec_options(codec_options)
    buffered, view = get_data_and_view(data)
    records, leftover, _ = _frame_or_truncate(buffered, view, opts, record_filter=record_filter)
    yield from records
    if leftover < len(buffered):
        raise TruncatedBSONStream(
            "objsize too large"
            if len(buffered) - leftover >= _MIN_DOCUMENT_SIZE
            else "not enough data for a BSON document",
            records,
        )


class BSONBatch:
    """A framed service batch of concatenated BSON documents.

    The batch holds one buffer and frames its documents on demand. Records
    remember their service batch (:attr:`batch_id`), their position in the
    physical batch (:attr:`~BSONBatchRecord.index` and
    :attr:`~BSONBatchRecord.offset`), and the raw bytes needed to decode
    them later, independently of how an application chose to chunk its
    submissions.

    .. versionadded:: 4.20.2
    """

    __slots__ = (
        "_batch_id",
        "_codec_options",
        "_data",
        "_decoded_spans",
        "_read_bytes",
        "_records",
        "_view",
    )

    def __init__(
        self,
        data: Any,
        codec_options: CodecOptions[Any] | None = None,
        *,
        batch_id: bytes | None = None,
    ) -> None:
        from bson import get_data_and_view

        self._codec_options = _codec_options(codec_options)
        self._data, self._view = get_data_and_view(data)
        self._batch_id = hashlib.sha256(self._data).digest() if batch_id is None else batch_id
        self._records: list[BSONBatchRecord] | None = None
        self._read_bytes = 0
        self._decoded_spans: list[tuple[int, int]] = []

    @property
    def batch_id(self) -> bytes:
        """A stable 32-byte identity derived from the batch contents."""
        return self._batch_id

    @property
    def batch_id_hex(self) -> str:
        """The hex-encoded :attr:`batch_id`."""
        return self._batch_id.hex()

    @property
    def codec_options(self) -> CodecOptions[Any]:
        """The codec options used to decode records in this batch."""
        return self._codec_options

    @property
    def read_bytes(self) -> int:
        """The bytes touched while framing and selectively decoding records."""
        return self._read_bytes

    def _account(self, count: int) -> None:
        self._read_bytes += count

    def frame(self) -> list[BSONBatchRecord]:
        """Frame every document, raising on a truncated or corrupt batch."""
        if self._records is None:
            records, leftover, _ = _frame_or_truncate(
                self._data, self._view, self._codec_options, read_counter=self._account
            )
            if leftover < len(self._data):
                raise TruncatedBSONStream(
                    "objsize too large"
                    if len(self._data) - leftover >= _MIN_DOCUMENT_SIZE
                    else "not enough data for a BSON document",
                    records,
                )
            self._records = records
        return self._records

    def validate(self) -> list[BSONBatchRecord]:
        """Frame and fully decode every record in the batch.

        A truncated tail raises :class:`~bson.errors.TruncatedBSONStream`;
        a complete record whose contents are invalid raises
        :class:`~bson.errors.InvalidBSONDocument`.
        """
        records = self.frame()
        for record in records:
            self._touch(record)
            record.decode()
        return records

    def _touch(self, record: BSONBatchRecord) -> None:
        span = (record.offset, record.offset + record.size)
        if span not in self._decoded_spans:
            self._decoded_spans.append(span)
            self._read_bytes += record.size

    def records(self, indices: Iterable[int] | None = None) -> list[BSONBatchRecord]:
        """Return framed records, optionally restricted to given indices.

        The batch is framed once, but only the requested records are
        decoded (lazily, by the caller), and only their byte spans are
        counted toward :attr:`read_bytes`.
        """
        framed = self.frame()
        if indices is None:
            return framed
        selected: list[BSONBatchRecord] = []
        for position in sorted(set(indices)):
            if position < 0 or position >= len(framed):
                raise IndexError(position)
            record = framed[position]
            self._touch(record)
            selected.append(record)
        return selected

    def __len__(self) -> int:
        return len(self.frame())

    def __iter__(self) -> Iterator[BSONBatchRecord]:
        return iter(self.frame())

    def __getitem__(self, index: int) -> BSONBatchRecord:
        return self.records([index])[0]


@dataclass
class BSONBatchScanResult:
    """Outcome of scanning one batch in :func:`audit_batches`.

    .. versionadded:: 4.20.2
    """

    label: Any
    batch: BSONBatch
    records: list[BSONBatchRecord]
    truncation: TruncatedBSONStream | None
    invalid_document: InvalidBSONDocument | None


def audit_batches(
    batches: Iterable[tuple[Any, Any]],
    codec_options: CodecOptions[Any] | None = None,
    record_filter: Callable[[BSONBatchRecord], bool] | None = None,
) -> Iterator[BSONBatchScanResult]:
    """Scan a series of ``(label, batch_bytes)`` pairs.

    Each batch is framed independently; a truncated tail or invalid
    document in one batch never prevents later batches from being
    inspected. Complete records preceding a failure remain available on
    the returned result and on the raised exception. The caller-supplied
    ``label`` is echoed on each result so a scan can be correlated with its
    source.
    """
    for label, payload in batches:
        batch = BSONBatch(payload, codec_options)
        records: list[BSONBatchRecord] = []
        truncation: TruncatedBSONStream | None = None
        invalid_document: InvalidBSONDocument | None = None
        try:
            records.extend(scan_bson_stream(payload, codec_options, record_filter))
        except TruncatedBSONStream as exc:
            truncation = exc
            records = exc.records
        except InvalidBSONDocument as exc:
            invalid_document = exc
        yield BSONBatchScanResult(label, batch, records, truncation, invalid_document)


@dataclass
class ConfirmedRecord:
    """A record whose receipt an application has confirmed.

    .. versionadded:: 4.20.2
    """

    batch_id: bytes
    index: int
    offset: int
    size: int
    receipt: Any
    confirmed_at: datetime
    error: str | None = None

    @property
    def origin(self) -> tuple[bytes, int]:
        """The unique ``(batch_id, index)`` origin of this record."""
        return (self.batch_id, self.index)


class BSONBatchArchive:
    """An idempotent registry linking confirmed records to service batches.

    Confirmations are keyed by the physical origin ``(batch_id, index)``,
    so a bad document resubmitted through a later batch can never overwrite
    the record of the batch that originally carried it, and restarting the
    process never duplicates a confirmed origin.

    .. versionadded:: 4.20.2
    """

    def __init__(self) -> None:
        self._batches: dict[bytes, BSONBatch] = {}
        self._batch_paths: dict[bytes, str] = {}
        self._confirmed: dict[tuple[bytes, int], ConfirmedRecord] = {}

    @property
    def batches(self) -> Mapping[bytes, BSONBatch]:
        """The ingested service batches keyed by :attr:`BSONBatch.batch_id`."""
        return self._batches

    @property
    def confirmed(self) -> Mapping[tuple[bytes, int], ConfirmedRecord]:
        """The confirmed records keyed by ``(batch_id, index)`` origin."""
        return self._confirmed

    def ingest_batch(
        self,
        data: Any,
        codec_options: CodecOptions[Any] | None = None,
        *,
        path: str | None = None,
    ) -> BSONBatch:
        """Register a service batch, returning the existing one on repeat."""
        from bson import get_data_and_view

        opts = _codec_options(codec_options)
        buffered, _ = get_data_and_view(data)
        batch_id = hashlib.sha256(buffered).digest()
        existing = self._batches.get(batch_id)
        if existing is not None:
            return existing
        batch = BSONBatch(buffered, opts, batch_id=batch_id)
        self._batches[batch_id] = batch
        if path is not None:
            self._batch_paths[batch_id] = path
        return batch

    def get_record(self, batch_id: bytes, index: int) -> BSONBatchRecord:
        """Look up the framed record for a physical batch origin."""
        try:
            batch = self._batches[batch_id]
        except KeyError:
            raise KeyError(batch_id.hex()) from None
        return batch[index]

    def confirm(
        self,
        batch_id: bytes,
        index: int,
        receipt: Any,
        *,
        error: str | None = None,
        confirmed_at: datetime | None = None,
    ) -> ConfirmedRecord:
        """Record an application receipt for a physical batch origin.

        Re-confirming the same origin with the same receipt is idempotent
        and returns the stored confirmation. A different receipt for an
        already confirmed origin raises :class:`ValueError` instead of
        rewriting the prior record.
        """
        record = self.get_record(batch_id, index)
        origin = (batch_id, record.index)
        previous = self._confirmed.get(origin)
        if previous is not None:
            if previous.receipt != receipt:
                raise ValueError(
                    f"origin {origin!r} already confirmed with receipt {previous.receipt!r}"
                )
            return previous
        confirmed = ConfirmedRecord(
            batch_id=batch_id,
            index=record.index,
            offset=record.offset,
            size=record.size,
            receipt=receipt,
            confirmed_at=confirmed_at or datetime.now(tz=timezone.utc),
            error=error,
        )
        self._confirmed[origin] = confirmed
        return confirmed

    def save(self, path: str | PathLike[str]) -> None:
        """Persist batch manifests and confirmations as JSON Lines.

        Batches ingested without a ``path`` cannot be re-read by
        :meth:`load`; their confirmations are still written.
        """
        with open(path, "w", encoding="utf-8") as handle:
            for batch_id, batch in self._batches.items():
                entry = {
                    "type": "batch",
                    "batch_id": batch_id.hex(),
                    "path": self._batch_paths.get(batch_id),
                    "size": len(batch._data),
                }
                handle.write(json.dumps(entry) + "\n")
            for confirmed in self._confirmed.values():
                entry = {
                    "type": "confirm",
                    "batch_id": confirmed.batch_id.hex(),
                    "index": confirmed.index,
                    "offset": confirmed.offset,
                    "size": confirmed.size,
                    "receipt": confirmed.receipt,
                    "confirmed_at": confirmed.confirmed_at.isoformat(),
                    "error": confirmed.error,
                }
                handle.write(json.dumps(entry) + "\n")

    @classmethod
    def load(
        cls,
        path: str | PathLike[str],
        codec_options: CodecOptions[Any] | None = None,
    ) -> BSONBatchArchive:
        """Rebuild an archive from a file written by :meth:`save`.

        Relative batch paths are resolved against the archive file's
        directory. Each batch is re-framed and its digest verified, so the
        rebuilt records reflect the actual on-disk batches rather than the
        stored offsets alone.
        """
        archive = cls()
        base_dir = Path(path).resolve().parent
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                entry = json.loads(line)
                batch_id = bytes.fromhex(entry["batch_id"])
                if entry["type"] == "batch":
                    stored_path = entry["path"]
                    if stored_path is None:
                        raise InvalidBSON(
                            f"batch {batch_id.hex()} was ingested without a path and cannot reload"
                        )
                    batch_path = Path(stored_path)
                    if not batch_path.is_absolute():
                        batch_path = base_dir / batch_path
                    with open(batch_path, "rb") as batch_handle:
                        payload = batch_handle.read()
                    if hashlib.sha256(payload).digest() != batch_id:
                        raise InvalidBSON(
                            f"batch {batch_id.hex()} on disk no longer matches its stored digest"
                        )
                    archive.ingest_batch(payload, codec_options, path=stored_path)
                elif entry["type"] == "confirm":
                    if (batch_id, entry["index"]) in archive._confirmed:
                        continue
                    record = archive.get_record(batch_id, entry["index"])
                    if record.offset != entry["offset"] or record.size != entry["size"]:
                        raise InvalidBSON(
                            f"batch {batch_id.hex()} record {entry['index']} moved "
                            "since confirmation"
                        )
                    archive._confirmed[(batch_id, entry["index"])] = ConfirmedRecord(
                        batch_id=batch_id,
                        index=entry["index"],
                        offset=entry["offset"],
                        size=entry["size"],
                        receipt=entry["receipt"],
                        confirmed_at=datetime.fromisoformat(entry["confirmed_at"]),
                        error=entry["error"],
                    )
        return archive


def open_bson_file(
    file_obj: BinaryIO,
    codec_options: CodecOptions[Any] | None = None,
    record_filter: Callable[[BSONBatchRecord], bool] | None = None,
    *,
    max_window_bytes: int = MAX_WINDOW_BYTES,
) -> Iterator[BSONBatchRecord]:
    """Stream framed BSON records from an open binary file.

    The file is read in windows no larger than ``max_window_bytes``
    (default 64 MiB); a document straddling a window boundary is carried
    into the next read. Each yielded record owns its own bytes, so the
    working window is released while the caller processes the record.

    Raises :class:`~bson.errors.TruncatedBSONStream` when the file ends
    inside a document.
    """
    if max_window_bytes < _MIN_DOCUMENT_SIZE:
        raise ValueError("max_window_bytes must cover at least one minimum-sized document")
    opts = _codec_options(codec_options)
    carry = b""
    stream_position = 0
    next_index = 0
    while True:
        window = file_obj.read(max_window_bytes)
        if not window:
            if carry:
                completed, _, _ = _frame_or_truncate(
                    carry,
                    memoryview(carry),
                    opts,
                    stream_offset=stream_position,
                    start_index=next_index,
                )
                raise TruncatedBSONStream(
                    "objsize too large"
                    if len(carry) >= _MIN_DOCUMENT_SIZE
                    else "not enough data for a BSON document",
                    completed,
                )
            return
        buffered = carry + window
        view = memoryview(buffered)
        records, consumed, next_index = _frame_or_truncate(
            buffered,
            view,
            opts,
            stream_offset=stream_position,
            start_index=next_index,
            record_filter=record_filter,
        )
        for framed in records:
            # Give each record its own bytes so the window buffer can be
            # released as soon as the caller drops the frame.
            owned = bytes(buffered[framed._start : framed._start + framed.size])
            yield BSONBatchRecord(
                owned,
                memoryview(owned),
                0,
                framed.size,
                framed.index,
                opts,
                stream_offset=framed.offset,
            )
        carry = bytes(buffered[consumed:])
        stream_position += consumed
