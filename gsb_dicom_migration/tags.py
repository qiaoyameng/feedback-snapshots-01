"""Tag coordinates and small DICOM value codecs used by the migration toolkit.

The scenario is built from fictional, pixel-free device data, but every byte
handled here follows the DICOM encoding rules for Little Endian datasets
(Implicit VR and Explicit VR).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

IMPLICIT_VR_LITTLE_ENDIAN = "1.2.840.10008.1.2"
EXPLICIT_VR_LITTLE_ENDIAN = "1.2.840.10008.1.2.1"
EXPLICIT_VR_BIG_ENDIAN = "1.2.840.10008.1.2.2"

DICM_MAGIC = b"DICM"
PREAMBLE_LENGTH = 128

ITEM_TAG = 0xFFFEE000
ITEM_DELIMITATION_TAG = 0xFFFEE00D
SEQUENCE_DELIMITATION_TAG = 0xFFFEE0DD

# VRs whose Explicit VR header carries a reserved 2-byte field and a 32-bit
# length (12 byte header); all other VRs use an 8 byte header with 16-bit len.
LONG_HEADER_VRS = {
    "OB", "OD", "OF", "OL", "OV", "OW", "SQ", "UC", "UN", "UR", "UT",
}

# String VRs that are padded with trailing spaces to an even length.
SPACE_PADDED_VRS = {
    "AE", "AS", "CS", "DA", "DS", "DT", "IS", "LO", "LT", "SH", "ST",
    "TM", "UC", "UI", "UT",
}
NULL_PADDED_VRS = {"UI"}
NUMERIC_VRS = {"US", "SS", "UL", "SL", "FL", "FD"}


def tag(group: int, element: int) -> int:
    """Build a packed tag integer ``(group << 16) | element``."""
    return ((group & 0xFFFF) << 16) | (element & 0xFFFF)


def group_of(tag_value: int) -> int:
    return (tag_value >> 16) & 0xFFFF


def element_of(tag_value: int) -> int:
    return tag_value & 0xFFFF


def tag_hex(tag_value: int) -> str:
    return f"{group_of(tag_value):04X},{element_of(tag_value):04X}"


def tag_bytes_le(tag_value: int) -> bytes:
    return struct.pack("<HH", group_of(tag_value), element_of(tag_value))


def parse_tag(text: str | int | Sequence[int]) -> int:
    """Parse ``"0021,1001"``, ``"00211001"`` or ``(0x0021, 0x1001)``."""
    if isinstance(text, int):
        return text
    if isinstance(text, Sequence) and not isinstance(text, (str, bytes)):
        return tag(int(text[0]), int(text[1]))
    cleaned = str(text).replace(",", "").replace(" ", "").upper()
    if len(cleaned) == 8:
        return int(cleaned, 16)
    if "," in str(text):
        group_s, elem_s = str(text).split(",", 1)
        return tag(int(group_s, 16), int(elem_s, 16))
    raise ValueError(f"Unrecognised DICOM tag: {text!r}")


def creator_tag(group: int, slot: int) -> int:
    """Private Creator Data Element for a creator slot.

    A creator at ``(gggg,00xx)`` reserves the block ``(gggg,xx00..xxFF)``.
    """
    return tag(group, 0x0000 | (slot & 0xFF))


def block_base_tag(group: int, slot: int) -> int:
    """First tag of the private block reserved by creator slot ``slot``."""
    return tag(group, (slot & 0xFF) << 8)


def creator_slot_of(tag_value: int) -> int | None:
    """Return the creator slot (``0x01..0xFF``) when ``tag`` is a creator el."""
    element = element_of(tag_value)
    high = (element >> 8) & 0xFF
    low = element & 0xFF
    if high == 0 and 1 <= low <= 0xFF:
        return low
    return None


# A path step is either a packed tag (descend into the first item of a
# sequence) or ``(tag, item_index)`` to select a specific sequence item.
PathStep = int | tuple[int, int]
TagPath = tuple[PathStep, ...]


def path(*steps: PathStep | str | tuple) -> TagPath:
    """Build a :class:`TagPath`, accepting tag strings/ints and ``(tag, i)``."""
    result: list[PathStep] = []
    for step in steps:
        if isinstance(step, tuple):
            result.append((parse_tag(step[0]), int(step[1])))
        else:
            result.append(parse_tag(step))
    return tuple(result)


def path_to_json(path_value: TagPath | Sequence) -> list:
    encoded: list = []
    for step in path_value:
        if isinstance(step, tuple):
            encoded.append([tag_hex(step[0]), step[1]])
        else:
            encoded.append(tag_hex(step))
    return encoded


def path_from_json(raw_path: Sequence) -> TagPath:
    steps: list[PathStep] = []
    for step in raw_path:
        if isinstance(step, (list, tuple)):
            steps.append((parse_tag(step[0]), int(step[1])))
        else:
            steps.append(parse_tag(step))
    return tuple(steps)


@dataclass(frozen=True)
class DecodedValue:
    vr: str
    value: Any
    raw: bytes


def encode_value(vr: str, value: Any) -> bytes:
    """Encode a Python value to DICOM value field bytes for ``vr``."""
    vr = vr.upper()
    if vr in ("US",):
        values = value if isinstance(value, (list, tuple)) else [value]
        return b"".join(struct.pack("<H", int(v)) for v in values)
    if vr == "SS":
        values = value if isinstance(value, (list, tuple)) else [value]
        return b"".join(struct.pack("<h", int(v)) for v in values)
    if vr == "UL":
        values = value if isinstance(value, (list, tuple)) else [value]
        return b"".join(struct.pack("<I", int(v)) for v in values)
    if vr == "SL":
        values = value if isinstance(value, (list, tuple)) else [value]
        return b"".join(struct.pack("<i", int(v)) for v in values)
    if vr == "FL":
        values = value if isinstance(value, (list, tuple)) else [value]
        return b"".join(struct.pack("<f", float(v)) for v in values)
    if vr == "FD":
        values = value if isinstance(value, (list, tuple)) else [value]
        return b"".join(struct.pack("<d", float(v)) for v in values)
    if vr in ("OB", "OW", "UN"):
        if isinstance(value, str):
            return value.encode("latin-1")
        return bytes(value)
    if vr in SPACE_PADDED_VRS or vr in NULL_PADDED_VRS:
        if isinstance(value, (list, tuple)):
            text = "\\".join(str(v) for v in value)
        else:
            text = str(value)
        data = text.encode("ascii", errors="replace")
        pad = b"\x00" if vr in NULL_PADDED_VRS else b" "
        if len(data) % 2 == 1:
            data += pad
        return data
    if vr == "SQ":
        raise ValueError("Sequences are encoded structurally, not via encode_value")
    # Fall back to raw bytes / ASCII for unknown VRs.
    if isinstance(value, bytes):
        return value
    return str(value).encode("ascii")


def decode_value(vr: str | None, raw: bytes) -> Any:
    """Decode a raw value field using the declared VR.

    For implicit-VR private elements the VR is supplied by the device sheet /
    old-station declaration -- the bytes alone do not identify it.
    """
    if vr is None:
        return raw
    vr = vr.upper()
    if vr == "US":
        if len(raw) >= 2:
            return struct.unpack("<H", raw[:2])[0]
        return None
    if vr == "SS":
        if len(raw) >= 2:
            return struct.unpack("<h", raw[:2])[0]
        return None
    if vr == "UL":
        if len(raw) >= 4:
            return struct.unpack("<I", raw[:4])[0]
        return None
    if vr == "SL":
        if len(raw) >= 4:
            return struct.unpack("<i", raw[:4])[0]
        return None
    if vr == "FL" and len(raw) >= 4:
        return struct.unpack("<f", raw[:4])[0]
    if vr == "FD" and len(raw) >= 8:
        return struct.unpack("<d", raw[:8])[0]
    if vr in ("OB", "OW", "UN"):
        return raw
    if vr in NUMERIC_VRS:
        return raw
    text = raw.decode("ascii", errors="replace")
    if vr == "UI":
        return text.rstrip("\x00").strip()
    return text.rstrip("\x00 ").strip()


def is_printable_creator(raw: bytes) -> bool:
    """Heuristic used to spot Private Creator elements in Implicit VR streams."""
    if not raw or len(raw) > 16:
        return False
    stripped = raw.rstrip(b" \x00")
    if not 1 <= len(stripped) <= 16:
        return False
    return all(32 <= b < 127 for b in stripped)
