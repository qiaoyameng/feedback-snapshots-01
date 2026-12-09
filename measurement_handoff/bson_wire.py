"""Minimal BSON wire inspection and length-prefixed volume I/O.

The regression must prove the *original* BSON numeric type from the archive
bytes rather than trusting the fixture declaration.  :func:`find_top_level_type`
reads the BSON type byte of a top-level field, and the volume helpers read and
write concatenated length-prefixed BSON documents (the standard BSON stream
shape used by archive volumes).
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import TYPE_CHECKING

from .model import OriginalKind

if TYPE_CHECKING:
    from collections.abc import Iterator

# BSON element type bytes relevant to measurements.
WIRE_DOUBLE = 0x01
WIRE_STRING = 0x02
WIRE_DOCUMENT = 0x03
WIRE_ARRAY = 0x04
WIRE_BINARY = 0x05
WIRE_UNDEFINED = 0x06
WIRE_OBJECTID = 0x07
WIRE_BOOL = 0x08
WIRE_DATETIME = 0x09
WIRE_NULL = 0x0A
WIRE_REGEX = 0x0B
WIRE_DBPOINTER = 0x0C
WIRE_JAVASCRIPT = 0x0D
WIRE_SYMBOL = 0x0E
WIRE_CODEWSCOPE = 0x0F
WIRE_INT32 = 0x10
WIRE_TIMESTAMP = 0x11
WIRE_INT64 = 0x12
WIRE_DECIMAL128 = 0x13
WIRE_MINKEY = 0xFF
WIRE_MAXKEY = 0x7F

WIRE_TYPE_TO_KIND: dict[int, OriginalKind] = {
    WIRE_DOUBLE: OriginalKind.BSON_DOUBLE,
    WIRE_NULL: OriginalKind.BSON_NULL,
    WIRE_INT32: OriginalKind.BSON_INT32,
    WIRE_INT64: OriginalKind.BSON_INT64,
    WIRE_DECIMAL128: OriginalKind.BSON_DECIMAL128,
}


def _skip_payload(raw: bytes, pos: int, type_byte: int) -> int:
    """Return the offset just past the payload of one BSON element."""
    if type_byte in (WIRE_DOUBLE, WIRE_DATETIME, WIRE_TIMESTAMP):
        return pos + 8
    if type_byte in (WIRE_INT32, WIRE_BOOL):
        return pos + (1 if type_byte == WIRE_BOOL else 4)
    if type_byte == WIRE_INT64:
        return pos + 8
    if type_byte == WIRE_DECIMAL128:
        return pos + 16
    if type_byte == WIRE_OBJECTID:
        return pos + 12
    if type_byte in (WIRE_NULL, WIRE_UNDEFINED, WIRE_MINKEY, WIRE_MAXKEY):
        return pos
    if type_byte in (WIRE_STRING, WIRE_SYMBOL, WIRE_JAVASCRIPT):
        length = struct.unpack_from("<i", raw, pos)[0]
        return pos + 4 + length
    if type_byte in (WIRE_DOCUMENT, WIRE_ARRAY):
        length = struct.unpack_from("<i", raw, pos)[0]
        return pos + length
    if type_byte == WIRE_BINARY:
        length = struct.unpack_from("<i", raw, pos)[0]
        return pos + 4 + 1 + length
    if type_byte == WIRE_REGEX:
        end = raw.index(0, pos)
        end = raw.index(0, end + 1)
        return end + 1
    if type_byte == WIRE_DBPOINTER:
        length = struct.unpack_from("<i", raw, pos)[0]
        return pos + 4 + length + 12
    if type_byte == WIRE_CODEWSCOPE:
        length = struct.unpack_from("<i", raw, pos)[0]
        return pos + length
    raise ValueError(f"unsupported BSON type byte 0x{type_byte:02x} while scanning")


def find_top_level_type(raw: bytes, key: str) -> int | None:
    """Return the BSON type byte of ``key`` in a top-level document.

    Returns ``None`` when the key is absent.  The scan is linear in the
    document size and does not decode values.
    """
    if len(raw) < 5:
        raise ValueError("not a BSON document: too short")
    doc_length = struct.unpack_from("<i", raw, 0)[0]
    if doc_length > len(raw) or doc_length < 5:
        raise ValueError(f"invalid BSON document length {doc_length}")

    pos = 4
    key_bytes = key.encode("utf-8")
    while pos < doc_length - 1:
        type_byte = raw[pos]
        pos += 1
        key_end = raw.index(0, pos)
        field_key = raw[pos:key_end]
        pos = key_end + 1
        if field_key == key_bytes:
            return type_byte
        pos = _skip_payload(raw, pos, type_byte)
    return None


def wire_kind_for_field(raw: bytes, key: str) -> OriginalKind | None:
    """Map a top-level field's wire type to the original-kind enum."""
    type_byte = find_top_level_type(raw, key)
    if type_byte is None:
        return None
    try:
        return WIRE_TYPE_TO_KIND[type_byte]
    except KeyError:
        # A non-numeric field (e.g. receipt_display is a string) has no
        # measurement kind; callers handle that via the evidence marker.
        return OriginalKind.DISPLAY_RECEIPT if type_byte == WIRE_STRING else None


def iter_bson_bytes(stream: bytes) -> Iterator[bytes]:
    """Yield each concatenated BSON document in a volume byte string."""
    pos = 0
    total = len(stream)
    while pos < total:
        if total - pos < 4:
            raise ValueError("truncated BSON volume: missing length prefix")
        length = struct.unpack_from("<i", stream, pos)[0]
        if length < 5 or pos + length > total:
            raise ValueError(f"corrupt BSON volume at offset {pos}: length {length}")
        yield stream[pos : pos + length]
        pos += length


def iter_bson_volume(path: str | Path) -> Iterator[bytes]:
    """Stream BSON documents from a volume file without loading it all."""
    with Path(path).open("rb") as handle:
        prefix = handle.read(4)
        while prefix:
            if len(prefix) < 4:
                raise ValueError(f"truncated length prefix in {path}")
            length = struct.unpack("<i", prefix)[0]
            if length < 5:
                raise ValueError(f"invalid BSON document length {length} in {path}")
            body = handle.read(length - 4)
            if len(body) < length - 4:
                raise ValueError(f"truncated BSON document in {path}")
            yield prefix + body
            prefix = handle.read(4)


def write_bson_volume(path: str | Path, documents: Iterator[bytes] | list[bytes]) -> int:
    """Write concatenated BSON documents to a volume; return document count."""
    count = 0
    with Path(path).open("wb") as handle:
        for raw in documents:
            handle.write(raw)
            count += 1
    return count
