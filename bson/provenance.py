# Copyright 2026-present MongoDB, Inc.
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

"""BSON value provenance (data lineage) for archival verification.

This module traces every decoded BSON value back to the concrete bytes it
came from. Ordinary :func:`bson.decode` only keeps the decoded Python value;
:func:`decode_provenance` additionally records, for each field of each
document:

* the field path (document keys and array indices),
* the original BSON type (for example ``binary`` versus ``string``) and the
  binary subtype when applicable,
* the exact byte range of the whole BSON element and of the raw value
  payload within the source document,
* the value displayed under the :class:`~bson.codec_options.CodecOptions`
  used for that decode,
* a stable signature of those decode options (the sanctioned decode
  configuration for the archive).

Values that merely *display* identically (for example a BSON string, a BSON
binary decoded through a registered type decoder, and a sibling string that
all render as ``"Q7"``) therefore remain distinguishable: they have
different paths, BSON types and byte ranges. Use
:meth:`ProvenanceRegistry.same_display_groups` to list such false
agreements explicitly.

Provenance is collected by a separate, read-only walker that parses the BSON
byte layout directly. Ordinary :func:`bson.decode` output, field values and
performance are unchanged, and the recorded ranges do not depend on whether
the optional C extension is installed.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from bson.codec_options import DEFAULT_CODEC_OPTIONS, CodecOptions
from bson.errors import InvalidBSON

# BSON element type bytes.
_BSON_DOUBLE = 0x01
_BSON_STRING = 0x02
_BSON_OBJECT = 0x03
_BSON_ARRAY = 0x04
_BSON_BINARY = 0x05
_BSON_UNDEFINED = 0x06
_BSON_OID = 0x07
_BSON_BOOLEAN = 0x08
_BSON_DATETIME = 0x09
_BSON_NULL = 0x0A
_BSON_REGEX = 0x0B
_BSON_DBPOINTER = 0x0C
_BSON_CODE = 0x0D
_BSON_SYMBOL = 0x0E
_BSON_CODE_W_SCOPE = 0x0F
_BSON_INT32 = 0x10
_BSON_TIMESTAMP = 0x11
_BSON_INT64 = 0x12
_BSON_DECIMAL128 = 0x13
_BSON_MIN_KEY = 0xFF
_BSON_MAX_KEY = 0x7F

_BSON_TYPE_NAMES: dict[int, str] = {
    _BSON_DOUBLE: "double",
    _BSON_STRING: "string",
    _BSON_OBJECT: "embedded_document",
    _BSON_ARRAY: "array",
    _BSON_BINARY: "binary",
    _BSON_UNDEFINED: "undefined",
    _BSON_OID: "object_id",
    _BSON_BOOLEAN: "boolean",
    _BSON_DATETIME: "datetime",
    _BSON_NULL: "null",
    _BSON_REGEX: "regex",
    _BSON_DBPOINTER: "db_pointer",
    _BSON_CODE: "javascript",
    _BSON_SYMBOL: "symbol",
    _BSON_CODE_W_SCOPE: "javascript_with_scope",
    _BSON_INT32: "int32",
    _BSON_TIMESTAMP: "timestamp",
    _BSON_INT64: "int64",
    _BSON_DECIMAL128: "decimal128",
    _BSON_MIN_KEY: "min_key",
    _BSON_MAX_KEY: "max_key",
}

# Fixed-width value payloads, keyed by BSON type byte.
_FIXED_WIDTH: dict[int, int] = {
    _BSON_DOUBLE: 8,
    _BSON_OID: 12,
    _BSON_BOOLEAN: 1,
    _BSON_DATETIME: 8,
    _BSON_TIMESTAMP: 8,
    _BSON_INT32: 4,
    _BSON_INT64: 8,
    _BSON_DECIMAL128: 16,
}

# Types whose value payload is empty.
_EMPTY_VALUE_TYPES = frozenset((_BSON_NULL, _BSON_UNDEFINED, _BSON_MIN_KEY, _BSON_MAX_KEY))


class ByteRange(NamedTuple):
    """A half-open byte range ``[start, end)`` inside a source buffer."""

    start: int
    end: int

    def slice(self, source: bytes) -> bytes:
        """Return the source bytes covered by this range."""
        return source[self.start : self.end]

    @property
    def size(self) -> int:
        """Number of bytes in the range."""
        return self.end - self.start


class ProvenanceRecord(NamedTuple):
    """Lineage information for a single BSON value.

    :param path: Field path from the document root. Document fields are
        ``str`` keys and array elements are ``int`` indices.
    :param bson_type: The raw BSON type byte.
    :param bson_type_name: Human-readable name of the BSON type.
    :param element_range: Byte range of the whole BSON element (type byte,
        key and value).
    :param value_range: Byte range of the raw value payload (excluding the
        type byte and key). For a binary this is the payload bytes, for a
        string the UTF-8 bytes, for an embedded document the subdocument.
    :param subtype: The BSON binary subtype, or ``None`` for non-binary
        values.
    :param display: The value as decoded under the registry's codec options.
    :param codec_signature: Stable identity of the codec options that
        produced :attr:`display`.
    """

    path: tuple[str | int, ...]
    bson_type: int
    bson_type_name: str
    element_range: ByteRange
    value_range: ByteRange
    subtype: int | None
    display: Any
    codec_signature: str


class ChangedLink(NamedTuple):
    """A lineage link whose raw value changed between two archive versions."""

    path: tuple[str | int, ...]
    old: ProvenanceRecord
    new: ProvenanceRecord

    @property
    def old_range(self) -> ByteRange:
        """The value range in the old source buffer."""
        return self.old.value_range

    @property
    def new_range(self) -> ByteRange:
        """The value range in the new source buffer."""
        return self.new.value_range


class ProvenanceLink(NamedTuple):
    """A record paired with the registry (document) that owns it."""

    registry: ProvenanceRegistry
    record: ProvenanceRecord

    @property
    def display(self) -> Any:
        """The decoded display value of the linked record."""
        return self.record.display

    @property
    def origin(self) -> tuple[Any, tuple[str | int, ...], int, int | None]:
        """The distinguishing identity: document id, path, BSON type, subtype."""
        return (
            self.registry.document_id,
            self.record.path,
            self.record.bson_type,
            self.record.subtype,
        )

    @property
    def raw_value(self) -> bytes:
        """The raw value bytes of the linked record within its document."""
        return self.registry.value_bytes(self.record)


class ProvenanceDiff:
    """The result of comparing two :class:`ProvenanceRegistry` instances.

    Records are paired by field path, which is stable across versions even
    when byte positions shift because a corrected value has a different
    length. Only links whose raw value bytes changed are reported as
    :attr:`changed`; everything else keeps a bidirectional, queryable link.
    """

    __slots__ = ("_new_by_path", "_old_by_path", "added", "changed", "removed", "unchanged")

    def __init__(
        self,
        changed: list[ChangedLink],
        unchanged: list[ProvenanceRecord],
        added: list[ProvenanceRecord],
        removed: list[ProvenanceRecord],
        old_by_path: dict[tuple[str | int, ...], list[ProvenanceRecord]] | None = None,
        new_by_path: dict[tuple[str | int, ...], list[ProvenanceRecord]] | None = None,
    ) -> None:
        self.changed: list[ChangedLink] = changed
        self.unchanged: list[ProvenanceRecord] = unchanged
        self.added: list[ProvenanceRecord] = added
        self.removed: list[ProvenanceRecord] = removed
        self._old_by_path: dict[tuple[str | int, ...], list[ProvenanceRecord]] = old_by_path or {}
        self._new_by_path: dict[tuple[str | int, ...], list[ProvenanceRecord]] = new_by_path or {}

    @property
    def affected_paths(self) -> set[tuple[str | int, ...]]:
        """Paths whose links changed, appeared, or disappeared."""
        paths = {link.path for link in self.changed}
        paths.update(record.path for record in self.added)
        paths.update(record.path for record in self.removed)
        return paths

    @property
    def changed_count(self) -> int:
        """Number of lineage links whose raw value changed."""
        return len(self.changed)

    @property
    def verification_byte_count(self) -> int:
        """Total raw bytes that must be re-read to verify the changes.

        Only leaf links count: a container's raw bytes change whenever a
        value nested inside it changes, so the container itself adds no
        independent verification work. Verification is therefore bounded
        by the affected fields (and, across a batch, the affected
        documents) rather than the whole archive.
        """
        changed_paths = [link.path for link in self.changed]

        def has_descendant(path: tuple[str | int, ...]) -> bool:
            return any(
                other != path and len(other) > len(path) and other[: len(path)] == path
                for other in changed_paths
            )

        return sum(
            link.new.value_range.size for link in self.changed if not has_descendant(link.path)
        )

    def record_for(self, path: tuple[str | int, ...], version: str) -> ProvenanceRecord | None:
        """Look up a link by path in the ``"old"`` or ``"new"`` version.

        Both directions of every preserved link are reachable: an unchanged
        path resolves in either version and a changed path resolves to its
        version-specific record. The returned record always carries ranges
        relative to that version's own bytes, even when an unrelated change
        shifted the field's offset.
        """
        if version not in ("old", "new"):
            raise ValueError('version must be "old" or "new"')
        path_map = self._old_by_path if version == "old" else self._new_by_path
        records = path_map.get(path)
        if records:
            return records[0]
        if version == "old":
            for link in self.changed:
                if link.old.path == path:
                    return link.old
            candidates = self.unchanged + self.removed
        else:
            for link in self.changed:
                if link.new.path == path:
                    return link.new
            candidates = self.unchanged + self.added
        for record in candidates:
            if record.path == path:
                return record
        return None


class ProvenanceRegistry:
    """Lineage records for one BSON document within one decode configuration.

    Instances are produced by :func:`decode_provenance`; they are not
    normally constructed directly. All ranges are relative to
    :attr:`source`, the bytes of the single BSON document;
    :attr:`document_range` locates that document inside the input stream.
    """

    __slots__ = (
        "_by_path",
        "_records",
        "codec_options",
        "codec_signature",
        "document_id",
        "document_index",
        "document_range",
        "source",
    )

    def __init__(
        self,
        source: bytes,
        codec_options: CodecOptions[Any],
        codec_signature: str,
        document_index: int,
        document_range: ByteRange,
        document_id: Any,
        records: list[ProvenanceRecord],
    ) -> None:
        self.source: bytes = source
        self.codec_options: CodecOptions[Any] = codec_options
        self.codec_signature: str = codec_signature
        self.document_index: int = document_index
        self.document_range: ByteRange = document_range
        self.document_id: Any = document_id
        self._records: tuple[ProvenanceRecord, ...] = tuple(records)
        by_path: dict[tuple[str | int, ...], list[ProvenanceRecord]] = {}
        for record in self._records:
            by_path.setdefault(record.path, []).append(record)
        self._by_path = by_path

    @property
    def records(self) -> tuple[ProvenanceRecord, ...]:
        """All lineage records in document order."""
        return self._records

    def for_path(self, path: tuple[str | int, ...] | list[Any]) -> list[ProvenanceRecord]:
        """Return all records at a field path (normally at most one)."""
        return list(self._by_path.get(tuple(path), ()))

    def at_offset(self, offset: int) -> ProvenanceRecord | None:
        """Return the record whose element contains ``offset``, if any."""
        for record in self._records:
            if record.element_range.start <= offset < record.element_range.end:
                return record
        return None

    def with_display(self, value: Any) -> list[ProvenanceRecord]:
        """Return records whose decoded display value equals ``value``."""
        return [record for record in self._records if record.display == value]

    def same_display_groups(self) -> dict[str, list[ProvenanceRecord]]:
        """Group records that share a display value but differ in origin.

        Only groups with more than one distinct origin (path, BSON type or
        value range) are returned. Each group is a false agreement: the
        values look the same after decoding but come from different raw
        bytes or BSON types.
        """
        groups: dict[str, list[ProvenanceRecord]] = {}
        for record in self._records:
            groups.setdefault(repr(record.display), []).append(record)
        return {
            key: members
            for key, members in groups.items()
            if len(members) > 1
            and len(
                {
                    (member.path, member.bson_type, member.subtype, member.value_range)
                    for member in members
                }
            )
            > 1
        }

    def value_bytes(self, record: ProvenanceRecord) -> bytes:
        """Return the raw value bytes recorded by ``record``."""
        return record.value_range.slice(self.source)

    def element_bytes(self, record: ProvenanceRecord) -> bytes:
        """Return the whole raw element bytes recorded by ``record``."""
        return record.element_range.slice(self.source)

    def diff(self, newer: ProvenanceRegistry) -> ProvenanceDiff:
        """Compare this (older, signed) registry with a corrected one.

        Pairing is by field path. Raw value content (rather than byte
        offset) decides whether a link changed, so corrections that shift
        later offsets still produce exactly the links whose values changed.
        """
        if newer.codec_signature != self.codec_signature:
            raise ValueError(
                "cannot diff registries produced with different codec options: "
                f"{self.codec_signature!r} vs {newer.codec_signature!r}"
            )
        changed: list[ChangedLink] = []
        unchanged: list[ProvenanceRecord] = []
        for path, old_records in self._by_path.items():
            new_records = newer._by_path.get(path)
            if not new_records:
                continue
            old_record = old_records[0]
            new_record = new_records[0]
            if self.value_bytes(old_record) == newer.value_bytes(new_record):
                unchanged.append(old_record)
            else:
                changed.append(ChangedLink(path, old_record, new_record))
        removed = [
            record
            for path, records in self._by_path.items()
            if path not in newer._by_path
            for record in records
        ]
        added = [
            record
            for path, records in newer._by_path.items()
            if path not in self._by_path
            for record in records
        ]
        return ProvenanceDiff(
            changed,
            unchanged,
            added,
            removed,
            old_by_path=self._by_path,
            new_by_path=newer._by_path,
        )

    def __repr__(self) -> str:
        return (
            f"ProvenanceRegistry(document_index={self.document_index!r}, "
            f"document_id={self.document_id!r}, records={len(self._records)}, "
            f"codec_signature={self.codec_signature!r})"
        )


def _codec_signature(opts: CodecOptions[Any]) -> str:
    """Build a stable identity string for the effective decode options."""
    decoder_map = opts.type_registry._decoder_map
    decoders = sorted(
        (
            getattr(value_type, "__module__", ""),
            getattr(value_type, "__name__", repr(value_type)),
            getattr(decoder, "__module__", ""),
            getattr(decoder, "__name__", repr(decoder)),
        )
        for value_type, decoder in decoder_map.items()
    )
    return (
        f"document_class={opts.document_class.__name__};"
        f"uuid_representation={opts.uuid_representation};"
        f"datetime_conversion={opts.datetime_conversion};"
        f"unicode_decode_error_handler={opts.unicode_decode_error_handler};"
        f"tz_aware={opts.tz_aware};"
        f"type_decoders={decoders!r}"
    )


_MISSING = object()


def _lookup_display(decoded: Any, path: tuple[str | int, ...]) -> Any:
    """Find the decoded value at ``path`` inside a normally decoded document."""
    from bson.dbref import DBRef

    current: Any = decoded
    for part in path:
        if isinstance(part, int):
            try:
                current = current[part]
            except (IndexError, KeyError, TypeError):
                return _MISSING
        else:
            # A DBRef is decoded from an embedded document, so its raw
            # subdocument keys are exposed under different attribute names.
            if isinstance(current, DBRef) and part in ("$ref", "$id", "$db"):
                attribute = {"$ref": "collection", "$id": "id", "$db": "database"}[part]
                current = getattr(current, attribute)
                continue
            try:
                current = current[part]
            except (KeyError, TypeError):
                # Some decoders restructure documents (a Code exposes its
                # scope as an attribute rather than as a mapping key).
                current = getattr(current, part, _MISSING)
                if current is _MISSING:
                    return _MISSING
    return current


class _ProvenanceSink:
    """Walks one document's BSON bytes and accumulates lineage records."""

    def __init__(
        self,
        source: bytes,
        opts: CodecOptions[Any],
        signature: str,
        decoded: Any,
    ) -> None:
        from bson import _UNPACK_INT_FROM, _get_c_string, get_data_and_view

        self._data, self._view = get_data_and_view(source)
        self._opts = opts
        self._signature = signature
        self._decoded = decoded
        self._unpack_int_from = _UNPACK_INT_FROM
        self._get_c_string = _get_c_string
        self.records: list[ProvenanceRecord] = []
        self.document_id: Any = None

    def _emit(
        self,
        path: tuple[str | int, ...],
        element_type: int,
        element_start: int,
        element_end: int,
        value_start: int,
        value_end: int,
        subtype: int | None,
    ) -> ProvenanceRecord:
        display = _lookup_display(self._decoded, path)
        if display is _MISSING:
            display = None
        record = ProvenanceRecord(
            path=path,
            bson_type=element_type,
            bson_type_name=_BSON_TYPE_NAMES.get(element_type, f"unknown_0x{element_type:02x}"),
            element_range=ByteRange(element_start, element_end),
            value_range=ByteRange(value_start, value_end),
            subtype=subtype,
            display=display,
            codec_signature=self._signature,
        )
        self.records.append(record)
        if path == ("_id",):
            self.document_id = display
        return record

    def walk_document(self, position: int, obj_end: int, path: tuple[str | int, ...]) -> None:
        data = self._data
        end = obj_end - 1
        while position < end:
            element_start = position
            element_type = data[position]
            position += 1
            key, position = self._get_c_string(data, self._view, position, self._opts)
            value_start = position
            child_path = (*path, key)
            position = self._walk_value(
                element_type, child_path, element_start, value_start, obj_end
            )

    def walk_array(self, position: int, array_end: int, path: tuple[str | int, ...]) -> None:
        data = self._data
        index = 0
        while position < array_end:
            element_start = position
            element_type = data[position]
            position += 1
            # Array element keys ("0", "1", ...) are not part of the path.
            position = data.index(b"\x00", position) + 1
            value_start = position
            child_path = (*path, index)
            position = self._walk_value(
                element_type, child_path, element_start, value_start, array_end + 1
            )
            index += 1

    def _walk_value(
        self,
        element_type: int,
        path: tuple[str | int, ...],
        element_start: int,
        value_start: int,
        obj_end: int,
    ) -> int:
        data = self._data

        if element_type == _BSON_OBJECT:
            obj_size, sub_end = self._read_object_size(value_start, obj_end)
            self._emit(
                path,
                element_type,
                element_start,
                value_start + obj_size,
                value_start,
                value_start + obj_size,
                None,
            )
            self.walk_document(value_start + 4, sub_end, path)
            return value_start + obj_size

        if element_type == _BSON_ARRAY:
            size = self._unpack_int_from(data, value_start)[0]
            array_end = value_start + size - 1
            if data[array_end] != 0:
                raise InvalidBSON("bad eoo")
            self._emit(
                path,
                element_type,
                element_start,
                value_start + size,
                value_start,
                value_start + size,
                None,
            )
            self.walk_array(value_start + 4, array_end - 1, path)
            return value_start + size

        if element_type == _BSON_BINARY:
            length = self._unpack_int_from(data, value_start)[0]
            subtype = data[value_start + 4]
            payload_start = value_start + 5
            payload_length = length
            if subtype == 2:
                # Old binary subtype 2 wraps an extra int32 inner length.
                inner_length = self._unpack_int_from(data, payload_start)[0]
                if inner_length != length - 4:
                    raise InvalidBSON("invalid binary (st 2) - lengths don't match!")
                payload_start += 4
                payload_length = inner_length
            element_end = payload_start + payload_length
            self._emit(
                path,
                element_type,
                element_start,
                element_end,
                payload_start,
                element_end,
                subtype,
            )
            return element_end

        if element_type in (_BSON_STRING, _BSON_SYMBOL, _BSON_CODE):
            length = self._unpack_int_from(data, value_start)[0]
            content_start = value_start + 4
            content_end = content_start + length - 1
            if data[content_end] != 0:
                raise InvalidBSON("invalid end of string")
            self._emit(
                path,
                element_type,
                element_start,
                content_end + 1,
                content_start,
                content_end,
                None,
            )
            return content_end + 1

        if element_type == _BSON_CODE_W_SCOPE:
            total = self._unpack_int_from(data, value_start)[0]
            element_end = value_start + total
            string_length = self._unpack_int_from(data, value_start + 4)[0]
            scope_start = value_start + 8 + string_length
            _, scope_end = self._read_object_size(scope_start, element_end)
            self._emit(
                path,
                element_type,
                element_start,
                element_end,
                value_start,
                element_end,
                None,
            )
            self.walk_document(scope_start + 4, scope_end, (*path, "scope"))
            return element_end

        if element_type in _FIXED_WIDTH:
            width = _FIXED_WIDTH[element_type]
            self._emit(
                path,
                element_type,
                element_start,
                value_start + width,
                value_start,
                value_start + width,
                None,
            )
            return value_start + width

        if element_type in _EMPTY_VALUE_TYPES:
            self._emit(
                path,
                element_type,
                element_start,
                value_start,
                value_start,
                value_start,
                None,
            )
            return value_start

        if element_type == _BSON_REGEX:
            pattern_end = data.index(b"\x00", value_start) + 1
            flags_end = data.index(b"\x00", pattern_end) + 1
            self._emit(
                path,
                element_type,
                element_start,
                flags_end,
                value_start,
                flags_end,
                None,
            )
            return flags_end

        if element_type == _BSON_DBPOINTER:
            length = self._unpack_int_from(data, value_start)[0]
            string_end = value_start + 4 + length
            element_end = string_end + 12
            self._emit(
                path,
                element_type,
                element_start,
                element_end,
                value_start,
                element_end,
                None,
            )
            return element_end

        # Unknown type byte: normal decoding already validated the document,
        # so reaching here means the walker is out of sync.
        raise InvalidBSON(
            f"Detected unknown BSON type 0x{element_type:02x} while recording provenance"
        )

    def _read_object_size(self, position: int, obj_end: int) -> tuple[int, int]:
        from bson import _get_object_size

        return _get_object_size(self._data, position, obj_end)


def decode_provenance(
    data: Any,
    codec_options: CodecOptions[Any] | None = None,
) -> list[ProvenanceRegistry]:
    """Decode a stream of BSON documents while recording value provenance.

    :param data: concatenated, valid, BSON-encoded documents (any bytes-like
        object accepted by :func:`bson.decode_all`).
    :param codec_options: The :class:`~bson.codec_options.CodecOptions` used
        to produce display values, including any registered type decoders.
    :returns: One :class:`ProvenanceRegistry` per input document, in order.

    The function never mutates ``data`` and does not change the behavior of
    :func:`bson.decode` or :func:`bson.decode_all`. Display values are
    produced by the same decoder as :func:`bson.decode`, so ordinary reads
    keep exactly the values they had before.
    """
    from bson import _UNPACK_INT_FROM, _bson_to_dict, get_data_and_view

    opts: CodecOptions[Any] = codec_options or DEFAULT_CODEC_OPTIONS
    if not isinstance(opts, CodecOptions):
        raise TypeError("codec_options must be an instance of CodecOptions")

    raw_data, view = get_data_and_view(data)
    signature = _codec_signature(opts)
    data_len = len(raw_data)
    registries: list[ProvenanceRegistry] = []
    position = 0
    document_index = 0

    while position < data_len:
        if data_len - position < 5:
            raise InvalidBSON("not enough data for a BSON document")
        obj_size = _UNPACK_INT_FROM(raw_data, position)[0]
        if obj_size < 5:
            raise InvalidBSON("invalid message size")
        if data_len - position < obj_size:
            raise InvalidBSON("objsize too large")
        document_end = position + obj_size - 1
        if raw_data[document_end] != 0:
            raise InvalidBSON("bad eoo")

        document_bytes = bytes(view[position : position + obj_size])
        # A normal decode validates the document and supplies the display
        # values, keeping provenance output identical to bson.decode().
        decoded = _bson_to_dict(document_bytes, opts)
        sink = _ProvenanceSink(document_bytes, opts, signature, decoded)
        sink.walk_document(4, obj_size - 1, ())

        registry = ProvenanceRegistry(
            source=document_bytes,
            codec_options=opts,
            codec_signature=signature,
            document_index=document_index,
            document_range=ByteRange(position, position + obj_size),
            document_id=sink.document_id,
            records=sink.records,
        )
        registries.append(registry)
        position += obj_size
        document_index += 1

    return registries


def diff_archives(
    old: list[ProvenanceRegistry], newer: list[ProvenanceRegistry]
) -> dict[Any, ProvenanceDiff]:
    """Compare two archive versions of a multi-document stream.

    Registries are paired by their document ``_id`` when both versions have
    one, and by document index otherwise. The returned mapping only contains
    entries for documents whose lineage changed, so verification work is
    limited to the affected documents regardless of how many unrelated
    documents the batch holds.
    """
    old_by_id = {
        registry.document_id: registry for registry in old if registry.document_id is not None
    }
    results: dict[Any, ProvenanceDiff] = {}
    pair_count = max(len(old), len(newer))

    for index in range(pair_count):
        old_registry = old[index] if index < len(old) else None
        new_registry = newer[index] if index < len(newer) else None
        if old_registry is not None and new_registry is not None:
            key: Any = index
            if (
                new_registry.document_id is not None
                and old_by_id.get(new_registry.document_id) is old_registry
            ):
                key = new_registry.document_id
            diff = old_registry.diff(new_registry)
            if diff.affected_paths:
                results[key] = diff
        elif new_registry is not None:
            key = new_registry.document_id
            results[key if key is not None else index] = ProvenanceDiff(
                [],
                [],
                list(new_registry.records),
                [],
                new_by_path=new_registry._by_path,
            )
        else:
            assert old_registry is not None
            key = old_registry.document_id
            results[key if key is not None else index] = ProvenanceDiff(
                [],
                [],
                [],
                list(old_registry.records),
                old_by_path=old_registry._by_path,
            )
    return results


def same_display_groups(
    registries: list[ProvenanceRegistry],
) -> dict[str, list[ProvenanceLink]]:
    """Chain equal-looking values across all documents of one decode run.

    This is the cross-document form of
    :meth:`ProvenanceRegistry.same_display_groups`: the exported lineage
    manifest lists, for each shared display value, every
    :class:`ProvenanceLink` (document plus field record) that renders to it.
    A group with members of different documents, paths, BSON types or byte
    ranges is a false agreement rather than evidence the values are the
    same. Only groups with more than one distinct origin are returned.
    """
    groups: dict[str, list[ProvenanceLink]] = {}
    for registry in registries:
        for record in registry.records:
            groups.setdefault(repr(record.display), []).append(ProvenanceLink(registry, record))
    return {
        key: members
        for key, members in groups.items()
        if len({(link.origin, link.record.value_range) for link in members}) > 1
    }
