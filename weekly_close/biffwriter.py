"""Minimal writer for legacy ``.xls`` workbooks (BIFF8 records in an OLE2/CFB
container).

The reconciliation pipeline reads supplier reports with ``xlrd``; this module
exists so that the canonical scenario and the test-suite fixtures can be
generated as *real* old-format XLS files without relying on ``xlwt``/Excel.

Only the record subset needed for text/number grids is emitted:

* OLE2 compound document with one ``Workbook`` stream (512-byte sectors, FAT
  and a single directory sector);
* workbook globals: ``BOF``, ``CODEPAGE``, ``SST``, ``BOUNDSHEET``, ``EOF``;
* worksheet substreams: ``BOF``, ``DIMENSIONS``, ``LABELSST``/``NUMBER``,
  ``EOF``.

The output is verified by reading it back with the repository's own ``xlrd``.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

SECTOR_SIZE = 512
FREE_SECTOR = 0xFFFFFFFF
END_OF_CHAIN = 0xFFFFFFFE
FAT_SECTOR = 0xFFFFFFFD

OP_BOF = 0x0809
OP_EOF = 0x000A
OP_CODEPAGE = 0x0042
OP_BOUNDSHEET = 0x0085
OP_SST = 0x00FC
OP_DIMENSIONS = 0x0200
OP_NUMBER = 0x0203
OP_LABELSST = 0x00FD

BOF_VERSION_BIFF8 = 0x0600
BOF_TYPE_GLOBALS = 0x0005
BOF_TYPE_WORKSHEET = 0x0010


def _record(opcode: int, payload: bytes) -> bytes:
    return struct.pack("<HH", opcode, len(payload)) + payload


def _short_unicode(text: str) -> bytes:
    """``ShortXLUnicodeString``: 1-byte char count, flags, UTF-16LE bytes."""
    return bytes((len(text), 0x01)) + text.encode("utf-16-le")


def _long_unicode(text: str) -> bytes:
    """``XLUnicodeString``: 2-byte char count, flags, UTF-16LE bytes."""
    return struct.pack("<H", len(text)) + bytes((0x01,)) + text.encode("utf-16-le")


@dataclass
class SheetGrid:
    name: str
    rows: list[list[Any]] = field(default_factory=list)

    def dimensions(self) -> tuple[int, int, int, int]:
        row_count = len(self.rows)
        col_count = max((len(row) for row in self.rows), default=0)
        return 0, row_count, 0, col_count


class XlsWorkbookWriter:
    """Accumulate sheet grids and serialise a BIFF8 ``.xls`` file."""

    def __init__(self) -> None:
        self.sheets: list[SheetGrid] = []
        self._shared_strings: list[str] = []
        self._string_index: dict[str, int] = {}

    def add_sheet(self, name: str, rows: Sequence[Sequence[Any]] | None = None) -> SheetGrid:
        grid = SheetGrid(name=name, rows=[list(row) for row in (rows or [])])
        self.sheets.append(grid)
        return grid

    def intern_string(self, value: str) -> int:
        if value not in self._string_index:
            self._string_index[value] = len(self._shared_strings)
            self._shared_strings.append(value)
        return self._string_index[value]

    def _bof(self, stream_type: int) -> bytes:
        payload = struct.pack(
            "<HHHHII",
            BOF_VERSION_BIFF8,
            stream_type,
            0x1F63,  # build identifier
            0x00CC,  # build year
            0x00000001,  # history flags
            0x00000006,  # lowest BIFF version
        )
        return _record(OP_BOF, payload)

    def _sst_record(self) -> bytes:
        strings = b"".join(_long_unicode(text) for text in self._shared_strings)
        # LABELSST references count equals the number of text cells; unique
        # count is the SST length.  The two totals are allowed to differ.
        return _record(
            OP_SST,
            struct.pack("<II", self._label_cells, len(self._shared_strings)) + strings,
        )

    _label_cells: int = 0

    def _sheet_stream(self, sheet: SheetGrid) -> bytes:
        first_row, last_row, first_col, last_col = sheet.dimensions()
        parts = [self._bof(BOF_TYPE_WORKSHEET)]
        parts.append(
            _record(
                OP_DIMENSIONS,
                struct.pack("<IIHHH", first_row, last_row, first_col, last_col, 0),
            )
        )
        for row_index, row in enumerate(sheet.rows):
            for col_index, value in enumerate(row):
                if value is None or value == "":
                    continue
                if isinstance(value, bool):
                    # Booleans are rare in report grids; emit as text.
                    text = "TRUE" if value else "FALSE"
                    sst_index = self.intern_string(text)
                    self._label_cells += 1
                    parts.append(
                        _record(
                            OP_LABELSST,
                            struct.pack("<HHHI", row_index, col_index, 0, sst_index),
                        )
                    )
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    number = float(value)
                    if math.isnan(number) or math.isinf(number):
                        sst_index = self.intern_string(str(value))
                        self._label_cells += 1
                        parts.append(
                            _record(
                                OP_LABELSST,
                                struct.pack("<HHHI", row_index, col_index, 0, sst_index),
                            )
                        )
                    else:
                        parts.append(
                            _record(
                                OP_NUMBER,
                                struct.pack("<HHHd", row_index, col_index, 0, number),
                            )
                        )
                else:
                    text = str(value)
                    sst_index = self.intern_string(text)
                    self._label_cells += 1
                    parts.append(
                        _record(
                            OP_LABELSST,
                            struct.pack("<HHHI", row_index, col_index, 0, sst_index),
                        )
                    )
        parts.append(_record(OP_EOF, b""))
        return b"".join(parts)

    def _workbook_stream(self) -> bytes:
        self._label_cells = 0
        sheet_streams = [self._sheet_stream(sheet) for sheet in self.sheets]

        boundsheet_payloads: list[bytes] = []
        boundsheet_records_len = 0
        for sheet, stream in zip(self.sheets, sheet_streams):
            name_bytes = _short_unicode(sheet.name)
            # Offset is patched after the globals prefix length is known.
            payload = struct.pack("<iBB", 0, 0x00, 0x00) + name_bytes
            boundsheet_payloads.append(payload)
            boundsheet_records_len += 4 + len(payload)

        # Interning happened while building sheet streams; build SST now.
        sst = self._sst_record()
        globals_before_boundsheets = (
            len(self._bof(BOF_TYPE_GLOBALS))
            + len(_record(OP_CODEPAGE, struct.pack("<H", 0x04B0)))
            + len(sst)
        )
        globals_len = globals_before_boundsheets + boundsheet_records_len + len(
            _record(OP_EOF, b"")
        )

        globals_parts: list[bytes] = [
            self._bof(BOF_TYPE_GLOBALS),
            _record(OP_CODEPAGE, struct.pack("<H", 0x04B0)),
            sst,
        ]
        offset = globals_len
        for payload, stream in zip(boundsheet_payloads, sheet_streams):
            patched = struct.pack("<iBB", offset, 0x00, 0x00) + payload[6:]
            globals_parts.append(_record(OP_BOUNDSHEET, patched))
            offset += len(stream)
        globals_parts.append(_record(OP_EOF, b""))
        return b"".join(globals_parts) + b"".join(sheet_streams)

    @staticmethod
    def _directory_entry(name: str, entry_type: int, first_sid: int, size: int,
                         left: int = END_OF_CHAIN, right: int = END_OF_CHAIN,
                         root_child: int = END_OF_CHAIN) -> bytes:
        name_bytes = name.encode("utf-16-le") + b"\x00\x00"
        entry = bytearray(128)
        entry[0 : len(name_bytes)] = name_bytes
        struct.pack_into("<H", entry, 64, len(name_bytes))
        entry[66] = entry_type
        entry[67] = 0x01  # black colour
        struct.pack_into("<III", entry, 68, left, right, root_child)
        struct.pack_into("<I", entry, 116, first_sid)
        struct.pack_into("<I", entry, 120, size)
        return bytes(entry)

    def to_bytes(self) -> bytes:
        workbook = self._workbook_stream()
        # xlrd's minimal CFB reader routes streams smaller than the 4096-byte
        # mini-stream cutoff through the root mini-stream.  Emit the Workbook
        # stream as a regular FAT chain by padding past the cutoff; bytes after
        # the final BIFF EOF are never parsed.
        if len(workbook) < 4096:
            workbook += b"\x00" * (4096 - len(workbook))
        data_sector_count = max(1, (len(workbook) + SECTOR_SIZE - 1) // SECTOR_SIZE)
        if data_sector_count > 126:
            raise ValueError("Fixture workbook too large for the minimal single-FAT writer")

        # Sector 0 = FAT, sector 1 = directory, sectors 2.. = workbook data.
        fat = [FREE_SECTOR] * (SECTOR_SIZE // 4)
        fat[0] = FAT_SECTOR
        fat[1] = END_OF_CHAIN
        for index in range(data_sector_count):
            sid = 2 + index
            fat[sid] = sid + 1 if index < data_sector_count - 1 else END_OF_CHAIN
        fat_sector = struct.pack("<128I", *fat)

        root_entry = self._directory_entry(
            "Root Entry", entry_type=5, first_sid=END_OF_CHAIN, size=0,
            left=END_OF_CHAIN, right=END_OF_CHAIN, root_child=1,
        )
        workbook_entry = self._directory_entry(
            "Workbook", entry_type=2, first_sid=2, size=len(workbook),
        )
        directory_sector = root_entry + workbook_entry
        directory_sector += b"\x00" * (SECTOR_SIZE - len(directory_sector))

        header = bytearray(SECTOR_SIZE)
        header[0:8] = OLE_SIGNATURE
        struct.pack_into("<HH", header, 24, 0x003E, 0x0003)  # minor / major (512B sectors)
        struct.pack_into("<H", header, 28, 0xFFFE)  # little-endian marker
        struct.pack_into("<HH", header, 30, 9, 6)  # sector shifts
        struct.pack_into("<I", header, 40, 0)  # directory sectors (v3)
        struct.pack_into("<I", header, 44, 1)  # FAT sectors
        struct.pack_into("<I", header, 48, 1)  # first directory sector
        struct.pack_into("<I", header, 52, 0)  # transaction signature
        struct.pack_into("<I", header, 56, 4096)  # mini-stream cutoff
        struct.pack_into("<I", header, 60, END_OF_CHAIN)  # first mini-FAT
        struct.pack_into("<I", header, 64, 0)  # mini-FAT sectors
        struct.pack_into("<I", header, 68, END_OF_CHAIN)  # first DIFAT
        struct.pack_into("<I", header, 72, 0)  # DIFAT sectors
        difat = [FREE_SECTOR] * 109
        difat[0] = 0  # the single FAT sector
        struct.pack_into("<109I", header, 76, *difat)

        padded_workbook = workbook + b"\x00" * (data_sector_count * SECTOR_SIZE - len(workbook))
        return bytes(header) + fat_sector + directory_sector + padded_workbook

    def write(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.to_bytes())
        return path


def write_xls(path: str | Path, sheets: Iterable[tuple[str, Sequence[Sequence[Any]]]]) -> Path:
    """Convenience helper: ``sheets`` is ``(sheet_name, rows)`` pairs."""
    writer = XlsWorkbookWriter()
    for name, rows in sheets:
        writer.add_sheet(name, rows)
    return writer.write(path)
