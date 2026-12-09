"""Reproduce what the frozen driver returns and what each query version sees.

This module intentionally uses the public ``bson.decode`` entry point and,
additionally, the pure-Python element walker that still exists in this checkout.
The C extension is the native path; the Python walker is the reference path.
They must agree for the values under test.

The element bytes are built once by hand from the origin value, so the
reference path does not go through ``bson.encode``.  That keeps the comparison
focused on *decoding* and avoids relying on the C encoder for the reference
side.
"""

from __future__ import annotations

import struct
import uuid
from dataclasses import dataclass

import bson
from bson.binary import Binary
from bson.codec_options import DEFAULT_CODEC_OPTIONS, CodecOptions

from .model import _REPRESENTATION_TO_BSON

REPRESENTATIONS = (
    "UNSPECIFIED",
    "PYTHON_LEGACY",
    "JAVA_LEGACY",
    "CSHARP_LEGACY",
    "STANDARD",
)


def _single_binary_document(value: Binary) -> bytes:
    """Hand-build a one-element BSON document ``{"origin": <binary>}``.

    Only subtypes 0/3/4 are used by this rehearsal.  Subtype 2 has an extra
    inner length and is deliberately rejected rather than encoded incorrectly.
    """
    if value.subtype == 2:
        raise ValueError("subtype 2 is out of scope for this rehearsal")
    name = b"origin\x00"
    element = b"\x05" + name + struct.pack("<i", len(value)) + bytes([value.subtype]) + bytes(value)
    body = element + b"\x00"
    return struct.pack("<i", len(body) + 4) + body


@dataclass(frozen=True)
class DecodedIdentity:
    """The observable type + payload after decoding one element."""

    python_type: str
    subtype: int | None
    payload_hex: str
    decoded_uuid: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "python_type": self.python_type,
            "subtype": self.subtype,
            "payload_hex": self.payload_hex,
            "decoded_uuid": self.decoded_uuid,
        }


def _describe(value: object) -> DecodedIdentity:
    if isinstance(value, uuid.UUID):
        return DecodedIdentity("uuid.UUID", None, value.bytes.hex(), str(value))
    if isinstance(value, Binary):
        return DecodedIdentity("bson.binary.Binary", value.subtype, bytes(value).hex(), None)
    if isinstance(value, bytes):
        return DecodedIdentity("bytes", None, value.hex(), None)
    raise TypeError(f"unexpected BSON value type: {type(value)!r}")


def options_for(representation: str) -> CodecOptions:
    if representation == "UNSPECIFIED":
        return DEFAULT_CODEC_OPTIONS
    return CodecOptions(uuid_representation=_REPRESENTATION_TO_BSON[representation])


def decode_with_c(origin: Binary, representation: str) -> DecodedIdentity:
    """Native path: public bson.decode, compiled C extension when present."""
    payload = _single_binary_document(origin)
    return _describe(bson.decode(payload, options_for(representation))["origin"])


def decode_with_python(origin: Binary, representation: str) -> DecodedIdentity:
    """Reference path: force the pure-Python element walker.

    ``bson._bson_to_dict`` is replaced by the C extension at import time when
    the extension is available, but ``bson._elements_to_dict`` and
    ``bson._ELEMENT_GETTER`` remain importable.  We call them directly so the
    comparison does not depend on the extension.
    """
    payload = _single_binary_document(origin)
    data, view = bson.get_data_and_view(payload)
    result = bson._elements_to_dict(data, view, 4, len(data) - 1, options_for(representation))
    return _describe(result["origin"])


def decode_matrix(
    origin: Binary, representations: tuple[str, ...] = REPRESENTATIONS
) -> list[dict[str, object]]:
    rows = []
    for representation in representations:
        c = decode_with_c(origin, representation)
        py = decode_with_python(origin, representation)
        rows.append(
            {
                "representation": representation,
                "c_extension": c.as_dict(),
                "pure_python": py.as_dict(),
                "agree": c == py,
            }
        )
    return rows
