"""Minimal, dependency-light DICOM stream tree for byte-preserving edits.

pydicom is excellent for semantic reading and for writing the new-standard
exports, but an Implicit VR Little Endian file whose private structure is not
registered in a dictionary makes pydicom return private sequences as raw ``UN``
bytes.  The migration rules therefore need a small structural parser that is
driven by the *source file's own creator declarations* and the official device
sheet (VR hints).

The tree keeps the exact original encoded bytes of every untouched leaf
(``Leaf.raw``) and untouched sequence span (``Sequence.raw``).  Legacy exports
are produced by editing only the authorised leaves and re-emitting the tree,
so unknown components and third-party bytes survive byte-for-byte at element
level.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Iterator

from .tags import (
    ITEM_DELIMITATION_TAG,
    ITEM_TAG,
    LONG_HEADER_VRS,
    SEQUENCE_DELIMITATION_TAG,
    TagPath,
    creator_slot_of,
    decode_value,
    encode_value,
    group_of,
    is_printable_creator,
    tag_bytes_le,
)

UNDEFINED_LENGTH = 0xFFFFFFFF


class DicomStreamError(ValueError):
    pass


@dataclass
class Leaf:
    tag: int
    value: bytes
    vr: str | None = None
    raw: bytes | None = None
    source_implicit: bool = True

    def decode(self, vr: str | None = None):
        return decode_value(vr or self.vr, self.value)


@dataclass
class Item:
    elements: list["Node"] = field(default_factory=list)
    raw: bytes | None = None


@dataclass
class Sequence:
    tag: int
    items: list[Item] = field(default_factory=list)
    vr: str = "SQ"
    raw: bytes | None = None
    source_implicit: bool = True
    dirty: bool = False
    undefined: bool = False


Node = Leaf | Sequence


def _u16(buf: bytes, pos: int) -> int:
    return struct.unpack_from("<H", buf, pos)[0]


def _u32(buf: bytes, pos: int) -> int:
    return struct.unpack_from("<I", buf, pos)[0]


def _read_tag(buf: bytes, pos: int) -> int:
    """Read a wire tag (group LE u16, element LE u16) as packed tag int."""
    return (_u16(buf, pos) << 16) | _u16(buf, pos + 2)


def split_file(data: bytes) -> tuple[int, bytes, str | None]:
    """Split a DICOM file into ``(dataset_start, meta_bytes, transfer_syntax)``.

    The File Meta Information group is always Explicit VR Little Endian.
    """
    if len(data) >= 132 and data[128:132] == b"DICM":
        meta_start = 132
    else:
        meta_start = 0

    pos = meta_start
    dataset_start = len(data)
    transfer_syntax: str | None = None
    while pos + 8 <= len(data):
        element_tag = _read_tag(data, pos)
        if group_of(element_tag) != 0x0002:
            dataset_start = pos
            break
        vr = data[pos + 4:pos + 6].decode("ascii", errors="replace")
        if vr in LONG_HEADER_VRS:
            if pos + 12 > len(data):
                raise DicomStreamError("Truncated meta header")
            length = _u32(data, pos + 8)
            value_start = pos + 12
        else:
            length = _u16(data, pos + 6)
            value_start = pos + 8
        if length == UNDEFINED_LENGTH:
            raise DicomStreamError("Unexpected undefined length in file meta")
        value_end = value_start + length
        if value_end > len(data):
            raise DicomStreamError("Truncated file meta element")
        if element_tag == 0x00020010:  # TransferSyntaxUID
            transfer_syntax = decode_value("UI", data[value_start:value_end])
        pos = value_end
    else:
        dataset_start = len(data)

    return dataset_start, data[:dataset_start], transfer_syntax


def parse_elements(
    buf: bytes,
    start: int,
    end: int,
    implicit: bool,
    vr_hints: dict[int, str] | None = None,
    stop_at: set[int] | None = None,
) -> tuple[list[Node], int]:
    """Parse a flat element range.

    Returns ``(nodes, next_position)``.  When ``stop_at`` is given and a
    matching delimiter tag is encountered, parsing stops with the position
    pointing at that delimiter.
    """
    hints = vr_hints or {}
    nodes: list[Node] = []
    pos = start

    while pos < end:
        if pos + 8 > len(buf):
            raise DicomStreamError(f"Truncated element header at {pos}")
        element_tag = _read_tag(buf, pos)

        if stop_at and element_tag in stop_at:
            return nodes, pos
        if element_tag == ITEM_TAG:
            raise DicomStreamError("Unexpected Item tag outside a sequence")

        if implicit:
            length = _u32(buf, pos + 4)
            header_len = 8
            vr = hints.get(element_tag)
        else:
            vr = buf[pos + 4:pos + 6].decode("ascii", errors="replace")
            if vr in LONG_HEADER_VRS:
                length = _u32(buf, pos + 8)
                header_len = 12
            else:
                length = _u16(buf, pos + 6)
                header_len = 8

        value_start = pos + header_len
        if length == UNDEFINED_LENGTH:
            value_end = len(buf)
        else:
            value_end = value_start + length
            if value_end > end and end != len(buf):
                # Bounded range violation: still surface a clear error.
                raise DicomStreamError(
                    f"Element {tag_hex_safe(element_tag)} length overruns range"
                )
            if value_end > len(buf):
                raise DicomStreamError(
                    f"Element {tag_hex_safe(element_tag)} value truncated"
                )

        is_sequence = False
        if not implicit:
            is_sequence = vr == "SQ"
        elif vr == "SQ":
            is_sequence = True
        elif length == UNDEFINED_LENGTH:
            is_sequence = True
        elif length >= 4 and value_start + 4 <= value_end and _read_tag(buf, value_start) == ITEM_TAG:
            # Heuristic for private SQ written with defined Item lengths and
            # no dictionary VR (pydicom does this for unknown private SQs).
            is_sequence = True

        if is_sequence:
            seq = _parse_sequence_node(
                buf, pos, element_tag, length, value_start, value_end,
                implicit, vr, hints,
            )
            nodes.append(seq)
            if seq.undefined:
                # _parse_sequence_node consumes through the sequence delim.
                pos = seq._end_pos  # type: ignore[attr-defined]
            else:
                pos = value_end
            continue

        value = buf[value_start:value_end]
        nodes.append(
            Leaf(
                tag=element_tag,
                value=value,
                vr=vr,
                raw=buf[pos:value_end],
                source_implicit=implicit,
            )
        )
        pos = value_end

    return nodes, pos


def tag_hex_safe(tag_value: int) -> str:
    from .tags import tag_hex

    return tag_hex(tag_value)


def _parse_sequence_node(
    buf: bytes,
    elem_start: int,
    element_tag: int,
    length: int,
    value_start: int,
    value_end: int,
    implicit: bool,
    vr: str | None,
    hints: dict[int, str],
) -> Sequence:
    undefined = length == UNDEFINED_LENGTH
    if undefined:
        items, seq_delim_pos = parse_items(buf, value_start, len(buf), implicit, hints)
        end_pos = seq_delim_pos + 8  # consume Sequence Delimitation Item
        raw = buf[elem_start:end_pos]
        seq = Sequence(
            tag=element_tag, items=items, vr=vr or "SQ", raw=raw,
            source_implicit=implicit, undefined=True,
        )
        seq._end_pos = end_pos  # type: ignore[attr-defined]
        return seq

    items, consumed = parse_items(buf, value_start, value_end, implicit, hints)
    if consumed != value_end:
        # Defined-length SQ may contain a trailing delimiter in rare encodings.
        pass
    return Sequence(
        tag=element_tag, items=items, vr=vr or "SQ",
        raw=buf[elem_start:value_end], source_implicit=implicit,
        undefined=False,
    )


def parse_items(
    buf: bytes, start: int, end: int, implicit: bool, hints: dict[int, str]
) -> tuple[list[Item], int]:
    items: list[Item] = []
    pos = start
    while pos < end:
        if pos + 8 > len(buf):
            raise DicomStreamError("Truncated sequence item header")
        marker = _read_tag(buf, pos)
        if marker == SEQUENCE_DELIMITATION_TAG:
            return items, pos
        if marker != ITEM_TAG:
            raise DicomStreamError(
                f"Expected Item tag at {pos}, found {tag_hex_safe(marker)}"
            )
        item_length = _u32(buf, pos + 4)
        content_start = pos + 8
        item_raw_start = pos

        if item_length == UNDEFINED_LENGTH:
            elements, delim_pos = parse_elements(
                buf, content_start, end, implicit, hints,
                stop_at={ITEM_DELIMITATION_TAG},
            )
            item_end = delim_pos + 8
            items.append(Item(elements=elements, raw=buf[item_raw_start:item_end]))
            pos = item_end
        else:
            item_end = content_start + item_length
            if item_end > end and end != len(buf):
                raise DicomStreamError("Sequence item length overruns sequence")
            elements, _ = parse_elements(
                buf, content_start, item_end, implicit, hints
            )
            items.append(Item(elements=elements, raw=buf[item_raw_start:item_end]))
            pos = item_end
    return items, pos


def parse_dataset(
    data: bytes, implicit: bool, vr_hints: dict[int, str] | None = None
) -> list[Node]:
    nodes, _ = parse_elements(data, 0, len(data), implicit, vr_hints)
    return nodes


# ---------------------------------------------------------------------------
# Tree navigation and editing
# ---------------------------------------------------------------------------


def find_node(nodes: list[Node], tag_value: int) -> Node | None:
    for node in nodes:
        if node.tag == tag_value:
            return node
    return None


def find_sequence(nodes: list[Node], tag_value: int) -> Sequence:
    node = find_node(nodes, tag_value)
    if not isinstance(node, Sequence):
        raise DicomStreamError(f"Tag {tag_hex_safe(tag_value)} is not a sequence")
    return node


def _container_for_path(nodes: list[Node], path: TagPath) -> tuple[list[Node], int, list[Sequence]]:
    """Resolve all but the final path step.

    Returns the sibling element list for the leaf, the leaf tag and the
    ancestor sequences that must be marked dirty on mutation.
    """
    current = nodes
    ancestors: list[Sequence] = []
    for step in path[:-1]:
        if isinstance(step, tuple):
            seq_tag, item_index = step
            seq = find_sequence(current, seq_tag)
            if item_index >= len(seq.items):
                raise DicomStreamError(
                    f"Sequence {tag_hex_safe(seq_tag)} has no item {item_index}"
                )
            ancestors.append(seq)
            current = seq.items[item_index].elements
        else:
            node = find_node(current, step)
            if isinstance(node, Sequence):
                ancestors.append(node)
                current = node.items[0].elements
            else:
                raise DicomStreamError(
                    f"Path step {tag_hex_safe(step)} is not a sequence"
                )
    last = path[-1]
    leaf_tag = last[0] if isinstance(last, tuple) else last
    return current, leaf_tag, ancestors


def find_leaf(nodes: list[Node], path: TagPath) -> Leaf:
    container, leaf_tag, _ = _container_for_path(nodes, path)
    node = find_node(container, leaf_tag)
    if not isinstance(node, Leaf):
        raise DicomStreamError(f"Leaf {tag_hex_safe(leaf_tag)} not found at path")
    return node


def has_path(nodes: list[Node], path: TagPath) -> bool:
    try:
        find_leaf(nodes, path)
        return True
    except DicomStreamError:
        return False


def set_leaf_value(
    nodes: list[Node],
    path: TagPath,
    vr: str,
    value: object,
) -> Leaf:
    """Replace an existing leaf at ``path`` with an encoded new value."""
    container, leaf_tag, ancestors = _container_for_path(nodes, path)
    for index, node in enumerate(container):
        if node.tag == leaf_tag and isinstance(node, Leaf):
            new_leaf = Leaf(
                tag=leaf_tag,
                value=encode_value(vr, value),
                vr=vr,
                raw=None,
                source_implicit=(ancestors[0].source_implicit if ancestors else True),
            )
            container[index] = new_leaf
            for seq in ancestors:
                seq.dirty = True
                seq.raw = None
            return new_leaf
    raise DicomStreamError(f"Cannot set missing leaf {tag_hex_safe(leaf_tag)}")


def upsert_leaf(
    nodes: list[Node],
    path: TagPath,
    vr: str,
    value: object,
    source_implicit: bool = True,
) -> Leaf:
    """Insert or replace a leaf at ``path`` (the parent container must exist)."""
    container, leaf_tag, ancestors = _container_for_path(nodes, path)
    encoded = encode_value(vr, value)
    for index, node in enumerate(container):
        if node.tag == leaf_tag and isinstance(node, Leaf):
            new_leaf = Leaf(
                tag=leaf_tag, value=encoded, vr=vr, raw=None,
                source_implicit=source_implicit,
            )
            container[index] = new_leaf
            for seq in ancestors:
                seq.dirty = True
                seq.raw = None
            return new_leaf
    new_leaf = Leaf(
        tag=leaf_tag, value=encoded, vr=vr, raw=None,
        source_implicit=source_implicit,
    )
    container.append(new_leaf)
    for seq in ancestors:
        seq.dirty = True
        seq.raw = None
    return new_leaf


def iter_leaves(nodes: list[Node], prefix: TagPath = ()) -> Iterator[tuple[TagPath, Leaf]]:
    for node in nodes:
        if isinstance(node, Leaf):
            yield prefix + (node.tag,), node
        else:
            for item_index, item in enumerate(node.items):
                child_prefix = prefix + ((node.tag, item_index),)
                yield from iter_leaves(item.elements, child_prefix)


@dataclass(frozen=True)
class CreatorDeclaration:
    group: int
    slot: int
    creator: str
    path: TagPath


def discover_creators(nodes: list[Node], prefix: TagPath = ()) -> list[CreatorDeclaration]:
    """Find every Private Creator declaration, including inside sequence items.

    Private groups have odd group numbers and creator elements have the shape
    ``(gggg,00xx)`` (``xx`` in 1..255) with a printable LO value.  In Implicit
    VR streams the header carries no VR, so the tag shape + value heuristic is
    used; even-numbered standard groups (e.g. ``(0008,0020)`` StudyDate) are
    excluded by the odd-group rule.
    """
    found: list[CreatorDeclaration] = []
    for path, leaf in iter_leaves(nodes, prefix):
        leaf_tag = path[-1]
        leaf_tag = leaf_tag[0] if isinstance(leaf_tag, tuple) else leaf_tag
        group = group_of(leaf_tag)
        if (group & 1) == 0:
            continue
        slot = creator_slot_of(leaf.tag)
        if slot is None:
            continue
        text = leaf.decode("LO")
        raw = leaf.value
        if text and is_printable_creator(raw):
            found.append(
                CreatorDeclaration(
                    group=group,
                    slot=slot,
                    creator=text,
                    path=path,
                )
            )
    return found


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def _encode_leaf_header(leaf: Leaf, implicit: bool) -> bytes:
    if implicit:
        return tag_bytes_le(leaf.tag) + struct.pack("<I", len(leaf.value))
    vr = (leaf.vr or "UN").upper()
    if vr in LONG_HEADER_VRS:
        return (
            tag_bytes_le(leaf.tag)
            + vr.encode("ascii")
            + b"\x00\x00"
            + struct.pack("<I", len(leaf.value))
        )
    return tag_bytes_le(leaf.tag) + vr.encode("ascii") + struct.pack("<H", len(leaf.value))


def serialize_leaf(leaf: Leaf, implicit: bool) -> bytes:
    if leaf.raw is not None and leaf.source_implicit == implicit:
        # Reuse the exact original encoded element when the legacy export keeps
        # the source transfer syntax; unknown components stay byte-identical.
        return leaf.raw
    return _encode_leaf_header(leaf, implicit) + leaf.value


def serialize_item(item: Item, implicit: bool) -> bytes:
    payload = serialize_nodes(item.elements, implicit)
    return tag_bytes_le(ITEM_TAG) + struct.pack("<I", len(payload)) + payload


def serialize_sequence(seq: Sequence, implicit: bool) -> bytes:
    if seq.raw is not None and not seq.dirty and seq.source_implicit == implicit:
        return seq.raw
    payload_parts: list[bytes] = []
    for item in seq.items:
        payload_parts.append(serialize_item(item, implicit))
    payload = b"".join(payload_parts)
    if implicit:
        header = tag_bytes_le(seq.tag) + struct.pack("<I", len(payload))
    else:
        header = (
            tag_bytes_le(seq.tag)
            + b"SQ"
            + b"\x00\x00"
            + struct.pack("<I", len(payload))
        )
    return header + payload


def serialize_node(node: Node, implicit: bool) -> bytes:
    if isinstance(node, Leaf):
        return serialize_leaf(node, implicit)
    return serialize_sequence(node, implicit)


def serialize_nodes(nodes: list[Node], implicit: bool, sort_tags: bool = True) -> bytes:
    ordered = sorted(nodes, key=lambda n: n.tag) if sort_tags else nodes
    return b"".join(serialize_node(node, implicit) for node in ordered)


def serialize_file(meta_bytes: bytes, nodes: list[Node], implicit: bool) -> bytes:
    """Rebuild a complete DICOM file reusing the original file-meta bytes."""
    return meta_bytes + serialize_nodes(nodes, implicit)
