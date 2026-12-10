"""Selective single-pass metadata extraction for the bench indexes.

Reads only the control elements the indexes need. Everything else -
pixel data, long private texts, unrequested elements - is stepped over
with seeks and never read. The detail sequence is deferred on the first
pass and only its requested item is parsed, on demand, from its recorded
file offset.
"""

from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass
from typing import BinaryIO, Callable

from pydicom.filereader import (
    _read_file_meta_info,
    data_element_generator,
    read_preamble,
)
from pydicom.uid import UID
from pydicom.valuerep import EXPLICIT_VR_LENGTH_32

PIXEL_DATA_TAG = 0x7FE00010
ITEM_TAG = 0xFFFEE000
ITEM_DELIMITATION_TAG = 0xFFFEE00D
SEQUENCE_DELIMITATION_TAG = 0xFFFEE0DD
UNDEFINED_LENGTH = 0xFFFFFFFF

PATIENT_ID_TAG = 0x00100020
STUDY_DATE_TAG = 0x00080020
MODALITY_TAG = 0x00080060
SOP_INSTANCE_UID_TAG = 0x00080018
SERIES_DESCRIPTION_TAG = 0x0008103E

#: Anything longer than this is deferred (seek-skipped) instead of read.
DEFAULT_DEFER_SIZE = 1024


class DescriptionState:
    """Tri-state for the normal index: a genuinely empty description is
    distinguishable from one that was never requested (and from one that
    is simply absent from the record)."""

    NOT_REQUESTED = "not_requested"
    ABSENT = "absent"
    EMPTY = "empty"
    PRESENT = "present"


@dataclass(frozen=True)
class DetailSpec:
    """Which sub-sequence item feeds the text (detail) index."""

    sequence_tag: int = 0x00131010
    text_tag: int = 0x00131011
    item_index: int = 1  # the second item


@dataclass
class FileRecord:
    """Everything both indexes need from one file, plus its generation."""

    relpath: str
    size: int
    mtime_ns: int
    digest: str = ""
    patient_id: str | None = None
    study_date: str | None = None
    modality: str | None = None
    sop_instance_uid: str | None = None
    description_state: str = DescriptionState.NOT_REQUESTED
    description: str | None = None
    detail_text: str | None = None
    detail_scanned: bool = False
    pending: bool = False
    sequence_offset: int | None = None
    sequence_length: int | None = None

    @property
    def file_key(self) -> str:
        return self.sop_instance_uid or self.relpath

    @property
    def partition(self) -> tuple[str, str]:
        return (self.patient_id or "", self.study_date or "")

    def stat_matches(self, other: "FileRecord") -> bool:
        return self.size == other.size and self.mtime_ns == other.mtime_ns

    def content_key(self) -> tuple:
        """The indexed content; a replacement that leaves this unchanged
        (e.g. pixel-only) does not require re-emitting any index item."""
        return (
            self.digest,
            self.patient_id,
            self.study_date,
            self.modality,
            self.sop_instance_uid,
            self.description_state,
            self.description,
            self.detail_text,
            self.detail_scanned,
            self.pending,
        )


def _decode_text(raw: bytes) -> str:
    for encoding in ("utf-8", "latin-1"):
        try:
            return raw.decode(encoding).rstrip("\0").strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace").rstrip("\0").strip()


def _stop_at_pixels(tag, vr, length) -> bool:
    return int(tag) == PIXEL_DATA_TAG


def _element_header(
    fp: BinaryIO, is_implicit_vr: bool, endian: str
) -> tuple[int, str | None, int] | None:
    """Read one element header; returns (tag, vr, length) or None at EOF."""
    data = fp.read(8)
    if len(data) < 8:
        return None
    if is_implicit_vr:
        group, elem, length = struct.unpack(f"{endian}HHL", data)
        return group << 16 | elem, None, length
    group, elem, vr_bytes, length = struct.unpack(f"{endian}HH2sH", data)
    vr = vr_bytes.decode("ascii", "replace")
    if vr in EXPLICIT_VR_LENGTH_32:
        extra = fp.read(4)
        if len(extra) < 4:
            return None
        length = struct.unpack(f"{endian}L", extra)[0]
    return group << 16 | elem, vr, length


def _skip_value(
    fp: BinaryIO, vr: str | None, length: int, is_implicit_vr: bool, endian: str
) -> None:
    """Step over a value without reading it (only headers are consumed for
    undefined-length containers)."""
    if length != UNDEFINED_LENGTH:
        fp.seek(length, os.SEEK_CUR)
        return
    # Undefined length: a sequence of items (possibly nested).
    while True:
        header = fp.read(8)
        if len(header) < 8:
            return
        group, elem, item_length = struct.unpack(f"{endian}HHL", header)
        tag = group << 16 | elem
        if tag == SEQUENCE_DELIMITATION_TAG:
            return
        if tag == ITEM_TAG:
            _skip_item(fp, item_length, is_implicit_vr, endian)


def _skip_item(
    fp: BinaryIO, length: int, is_implicit_vr: bool, endian: str
) -> None:
    if length != UNDEFINED_LENGTH:
        fp.seek(length, os.SEEK_CUR)
        return
    while True:
        header = _element_header(fp, is_implicit_vr, endian)
        if header is None:
            return
        tag, vr, length = header
        if tag == ITEM_DELIMITATION_TAG:
            return
        _skip_value(fp, vr, length, is_implicit_vr, endian)


def _read_item_text(
    fp: BinaryIO,
    item_length: int,
    text_tag: int,
    is_implicit_vr: bool,
    endian: str,
) -> str | None:
    """Read only the requested text element out of one sequence item."""
    end = None if item_length == UNDEFINED_LENGTH else fp.tell() + item_length
    while end is None or fp.tell() < end:
        header = _element_header(fp, is_implicit_vr, endian)
        if header is None:
            return None
        tag, vr, length = header
        if tag == ITEM_DELIMITATION_TAG:
            return None
        if tag == text_tag and length != UNDEFINED_LENGTH:
            return _decode_text(fp.read(length))
        _skip_value(fp, vr, length, is_implicit_vr, endian)
    return None


def read_detail_text(
    fp: BinaryIO,
    sequence_offset: int,
    spec: DetailSpec,
    is_implicit_vr: bool,
    is_little_endian: bool,
) -> str | None:
    """Parse only the requested item of the detail sequence at
    ``sequence_offset``. All other items are stepped over with seeks."""
    endian = "<" if is_little_endian else ">"
    fp.seek(sequence_offset)
    index = 0
    while True:
        header = fp.read(8)
        if len(header) < 8:
            return None
        group, elem, item_length = struct.unpack(f"{endian}HHL", header)
        tag = group << 16 | elem
        if tag == SEQUENCE_DELIMITATION_TAG:
            return None
        if tag != ITEM_TAG:
            return None
        if index == spec.item_index:
            return _read_item_text(
                fp, item_length, spec.text_tag, is_implicit_vr, endian
            )
        _skip_item(fp, item_length, is_implicit_vr, endian)
        index += 1


def _transfer_syntax_flags(fp: BinaryIO) -> tuple[bool, bool]:
    meta = _read_file_meta_info(fp)
    ts: UID = meta.TransferSyntaxUID
    return ts.is_implicit_VR, ts.is_little_endian


def read_control_record(
    path: str | os.PathLike[str],
    relpath: str,
    opener: Callable,
    want_description: bool,
    spec: DetailSpec,
    defer_size: int = DEFAULT_DEFER_SIZE,
) -> FileRecord:
    """First pass: read only the control elements (never the pixel region,
    never long private texts). The detail sequence location is recorded
    but its content is left unread."""
    stat = os.stat(path)
    record = FileRecord(relpath=relpath, size=stat.st_size, mtime_ns=stat.st_mtime_ns)

    needed = {
        PATIENT_ID_TAG,
        STUDY_DATE_TAG,
        MODALITY_TAG,
        SOP_INSTANCE_UID_TAG,
        spec.sequence_tag,
    }
    if want_description:
        needed.add(SERIES_DESCRIPTION_TAG)
    else:
        record.description_state = DescriptionState.NOT_REQUESTED

    with opener(path) as fp:
        preamble = read_preamble(fp, False)
        if preamble is None:
            fp.seek(0)
        is_implicit_vr, is_little_endian = _transfer_syntax_flags(fp)

        generator = data_element_generator(
            fp,
            is_implicit_vr,
            is_little_endian,
            stop_when=_stop_at_pixels,
            defer_size=defer_size,
            specific_tags=sorted(needed),
        )
        description_seen = False
        for raw in generator:
            tag = int(raw.tag)
            if tag == spec.sequence_tag:
                record.sequence_offset = raw.value_tell
                record.sequence_length = raw.length
            elif raw.value is None:
                continue  # deferred control element: leave unread
            else:
                text = _decode_text(raw.value)
                if tag == PATIENT_ID_TAG:
                    record.patient_id = text
                elif tag == STUDY_DATE_TAG:
                    record.study_date = text
                elif tag == MODALITY_TAG:
                    record.modality = text
                elif tag == SOP_INSTANCE_UID_TAG:
                    record.sop_instance_uid = text
                elif tag == SERIES_DESCRIPTION_TAG:
                    description_seen = True
                    record.description = text
        if want_description:
            if description_seen:
                record.description_state = (
                    DescriptionState.EMPTY
                    if record.description == ""
                    else DescriptionState.PRESENT
                )
            else:
                record.description_state = DescriptionState.ABSENT
                record.description = None

        digest = getattr(fp, "hexdigest", lambda: "")()

    record.digest = digest
    return record


def scan_detail(
    path: str | os.PathLike[str],
    record: FileRecord,
    opener: Callable,
    spec: DetailSpec,
) -> None:
    """Second pass: open the file again and read only the requested
    sub-sequence item. Folds the bytes read into the record digest so the
    generation covers everything the indexes used."""
    if record.sequence_offset is None:
        record.detail_text = None
        record.detail_scanned = True
        return
    with opener(path) as fp:
        preamble = read_preamble(fp, False)
        if preamble is None:
            fp.seek(0)
        is_implicit_vr, is_little_endian = _transfer_syntax_flags(fp)
        record.detail_text = read_detail_text(
            fp, record.sequence_offset, spec, is_implicit_vr, is_little_endian
        )
        detail_digest = getattr(fp, "hexdigest", lambda: "")()
    record.digest = hashlib.sha1(
        (record.digest + "|" + detail_digest).encode("ascii")
    ).hexdigest()
    record.detail_scanned = True
