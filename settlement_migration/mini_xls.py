"""Minimal BIFF8 (.xls) writer using only the standard library.

The environment has no xlwt/openpyxl and no network access, so the legacy
incoming files needed by the migration exercise are produced with this
hand-rolled writer.  It emits just enough of the OLE2 compound document and
BIFF8 workbook stream for :mod:`xlrd` (including ``formatting_info=True`` and
``merged_cells``) to parse every feature the migration relies on:

* LABELSST text cells backed by a shared string table (SST),
* NUMBER cells,
* MERGEDCELLS ranges,
* one worksheet per workbook with correct BOUNDSHEET offsets.

It is deliberately narrow in scope and not a general-purpose spreadsheet
library.
"""

import struct

# BIFF8 record opcodes used below.
XL_BOF = 0x0809
XL_EOF = 0x000A
XL_BOUNDSHEET = 0x0085
XL_CODEPAGE = 0x0042
XL_DATEMODE = 0x0022
XL_FONT = 0x0031
XL_FORMAT = 0x041E
XL_STYLE = 0x0293
XL_XF = 0x00E0
XL_SST = 0x00FC
XL_DIMENSION = 0x0200
XL_ROW = 0x0208
XL_NUMBER = 0x0203
XL_LABELSST = 0x00FD
XL_MERGEDCELLS = 0x00E5
XL_WRITEACCESS = 0x005C

# OLE2 sector identifiers.
EOCSID = -2
FREESID = -1
SATSID = -3
ENDOFCHAIN = 0xFFFFFFFE
FREESECT = 0xFFFFFFFF
FATSECT = 0xFFFFFFFD
NOSTREAM = 0xFFFFFFFF
DIRSECT = 0xFFFFFFFC

SECTOR_SIZE = 512
SHORT_SECTOR_SIZE = 64
MIN_STANDARD_STREAM = 4096


def _record(opcode, body=b""):
    return struct.pack("<HH", opcode, len(body)) + body


def _unicode_string(value, two_byte_length=True):
    """Encode a BIFF8 unicode string (uncompressed UTF-16-LE)."""
    encoded = value.encode("utf-16-le")
    length_format = "<H" if two_byte_length else "<B"
    return struct.pack(length_format, len(value)) + b"\x01" + encoded


def _font_record():
    # Default workbook font: 200 twips (10pt), regular, name "Calibri".
    fixed = struct.pack("<HHHHHBBB", 200, 0, 0x7FFF, 400, 0, 0, 0, 0)
    name = _unicode_string("Calibri", two_byte_length=False)
    return _record(XL_FONT, fixed + b"\x00" + name)


def _xf_record():
    # One bare XF (index 0): font 0, format 0, no alignment/border flags,
    # parent style index 0.  Layout is the BIFF8 20-byte XF record.
    return _record(
        XL_XF,
        struct.pack(
            "<HHHBBBBIiH",
            0,       # font index
            0,       # format key
            0,       # protection / parent style bits
            0,       # alignment byte 1
            0,       # rotation
            0,       # alignment byte 2
            0,       # used attributes
            0,       # border/background word 1
            0,       # border/background word 2
            0,       # border/background word 3
        ),
    )


def _sst_record(strings):
    body = struct.pack("<ii", len(strings), len(strings))
    for value in strings:
        body += _unicode_string(value)
    return _record(XL_SST, body)


def _bof_record(stream_type):
    # version 0x0600 => BIFF8; build/year follow the common Excel values.
    return _record(
        XL_BOF,
        struct.pack("<HHHHHH", 0x0600, stream_type, 0x0DBB, 0x07CC, 0, 6),
    )


def _dimension_record(nrows, ncols):
    return _record(
        XL_DIMENSION,
        struct.pack("<iixxH", 0, nrows, ncols),
    )


def _row_record(rowx, ncols):
    # row index, first/last used columns, then two reserved dwords, then
    # height/flags word and xf index word.
    return _record(
        XL_ROW,
        struct.pack(
            "<HHHHiHH",
            rowx,
            0,                 # first used column
            ncols - 1 if ncols else 0,  # last used column
            0x00F2,            # row height
            0,                 # reserved
            0x0100,            # default-height flags
            0x000F,            # default xf index
        ),
    )


def _number_record(rowx, colx, value):
    return _record(XL_NUMBER, struct.pack("<HHHd", rowx, colx, 0, value))


def _label_record(rowx, colx, sst_index):
    return _record(XL_LABELSST, struct.pack("<HHHi", rowx, colx, 0, sst_index))


def _merged_record(ranges):
    # MERGEDCELLS holds up to 1026 ranges per record.
    body = struct.pack("<H", len(ranges))
    for rlo, rhi, clo, chi in ranges:
        body += struct.pack("<HHHH", rlo, rhi - 1, clo, chi - 1)
    return _record(XL_MERGEDCELLS, body)


def _boundsheet_record(stream_offset, name):
    body = struct.pack("<iBB", stream_offset, 0, 0) + _unicode_string(
        name, two_byte_length=False
    )
    return _record(XL_BOUNDSHEET, body)


def _build_sheet_stream(rows, merged_ranges, sst_index):
    nrows = len(rows)
    ncols = max((len(row) for row in rows), default=0)
    parts = [_bof_record(0x10), _dimension_record(nrows, ncols)]
    for rowx, row in enumerate(rows):
        parts.append(_row_record(rowx, ncols))
        for colx, cell in enumerate(row):
            if cell is None or cell == "":
                continue
            if isinstance(cell, str):
                parts.append(_label_record(rowx, colx, sst_index[cell]))
            else:
                parts.append(_number_record(rowx, colx, float(cell)))
    if merged_ranges:
        for start in range(0, len(merged_ranges), 1026):
            parts.append(_merged_record(merged_ranges[start:start + 1026]))
    parts.append(_record(XL_EOF))
    return b"".join(parts)


def _build_workbook_stream(sheets):
    """Return the BIFF8 workbook stream bytes for a list of sheet dicts."""
    strings = []
    sst_index = {}

    def intern(value):
        if value not in sst_index:
            sst_index[value] = len(strings)
            strings.append(value)
        return sst_index[value]

    sheet_streams = []
    for sheet in sheets:
        for row in sheet["rows"]:
            for cell in row:
                if isinstance(cell, str) and cell != "":
                    intern(cell)
        sheet_streams.append(
            _build_sheet_stream(sheet["rows"], sheet.get("merged", []), sst_index)
        )

    core_parts = [
        _bof_record(0x05),
        _record(XL_CODEPAGE, struct.pack("<H", 1200)),
        _record(XL_DATEMODE, struct.pack("<H", 1)),
        _record(XL_WRITEACCESS, _unicode_string("migration", two_byte_length=False)),
        _font_record(),
        _xf_record(),
        _record(XL_STYLE, struct.pack("<HBB", 0x8000, 0, 0xFF)),
        _sst_record(strings),
    ]

    boundsheet_parts = [
        _boundsheet_record(0, sheet["name"]) for sheet in sheets
    ]
    globals_eof = _record(XL_EOF)
    first_sheet_offset = (
        sum(len(part) for part in core_parts)
        + sum(len(part) for part in boundsheet_parts)
        + len(globals_eof)
    )

    running = first_sheet_offset
    sheet_offsets = []
    for sheet_stream in sheet_streams:
        sheet_offsets.append(running)
        running += len(sheet_stream)
    boundsheet_parts = [
        _boundsheet_record(offset, sheet["name"])
        for offset, sheet in zip(sheet_offsets, sheets)
    ]

    globals_parts = core_parts + boundsheet_parts + [globals_eof]
    return b"".join(globals_parts) + b"".join(sheet_streams)


def _directory_entry(name, etype, colour, left, right, root, first_sid, size):
    name_encoded = name.encode("utf-16-le") + b"\x00\x00"
    entry = name_encoded
    entry = entry.ljust(64, b"\x00")[:64]
    entry += struct.pack(
        "<HBBiii",
        len(name_encoded),
        etype,
        colour,
        left,
        right,
        root,
    )
    entry += b"\x00" * 36  # CLSID (16) + state/bits + timestamps (20)
    entry += struct.pack("<ii", first_sid, size)
    entry += b"\x00" * 4  # trailing reserved bytes
    assert len(entry) == 128
    return entry


def _pad_sector(data):
    remainder = len(data) % SECTOR_SIZE
    if remainder:
        data += b"\x00" * (SECTOR_SIZE - remainder)
    return data


def write_workbook(path, sheets):
    """Write ``sheets`` to a BIFF8 .xls file readable by xlrd.

    ``sheets`` is a list of ``{"name": str, "rows": list[list],
    "merged": list[(rlo, rhi, clo, chi)]}`` mappings; merged ranges use
    half-open row/column indexes.
    """
    workbook = _build_workbook_stream(sheets)
    # Streams under 4096 bytes live in the mini stream container.  We do not
    # build one, so pad the workbook with zero-length unknown records (placed
    # after the final worksheet EOF, where no parser ever reads) to keep it in
    # the regular FAT-backed stream space.
    while len(workbook) < MIN_STANDARD_STREAM:
        workbook += struct.pack("<HH", 0x04EF, 0)

    # Lay out the data sectors: workbook stream first, then the directory.
    wb_sector_count = (len(workbook) + SECTOR_SIZE - 1) // SECTOR_SIZE
    wb_first_sid = 0
    wb_sectors = list(range(wb_sector_count))

    directory = b"".join([
        _directory_entry("Root Entry", 5, 1, -1, -1, 1, -2, 0),
        _directory_entry(
            "Workbook", 2, 1, -1, -1, -1,
            wb_first_sid, len(workbook),
        ),
    ])
    directory = _pad_sector(directory)
    dir_sector_count = len(directory) // SECTOR_SIZE
    dir_first_sid = wb_sector_count
    dir_sectors = list(range(dir_first_sid, dir_first_sid + dir_sector_count))

    total_data_sectors = wb_sector_count + dir_sector_count
    # A single FAT sector maps 128 sectors, which is ample here.
    fat_sector_sid = total_data_sectors
    total_sectors = total_data_sectors + 1

    fat = [FREESECT] * total_sectors
    for index, sid in enumerate(wb_sectors):
        fat[sid] = ENDOFCHAIN if index == len(wb_sectors) - 1 else sid + 1
    for index, sid in enumerate(dir_sectors):
        fat[sid] = ENDOFCHAIN if index == len(dir_sectors) - 1 else sid + 1
    fat[fat_sector_sid] = FATSECT

    fat_bytes = struct.pack("<%dI" % total_sectors, *fat)
    fat_bytes = _pad_sector(fat_bytes)

    header = bytearray(512)
    header[0:8] = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
    header[24:28] = struct.pack("<HH", 0x003E, 0x0003)
    header[28:30] = b"\xFE\xFF"
    header[30:34] = struct.pack("<HH", 9, 6)  # 512-byte / 64-byte sectors
    header[44:76] = struct.pack(
        "<iiiiiiii",
        1,                 # FAT sector count
        dir_first_sid,     # first directory sector
        0,                 # transaction signature
        MIN_STANDARD_STREAM,
        EOCSID,            # mini FAT first sector (none)
        0,                 # mini FAT sector count
        EOCSID,            # DIFAT first sector (none)
        0,                 # DIFAT sector count
    )
    # First 109 DIFAT entries live in the header.
    header[76:80] = struct.pack("<i", fat_sector_sid)
    for index in range(1, 109):
        header[76 + 4 * index:80 + 4 * index] = struct.pack("<i", FREESID)

    body = _pad_sector(workbook) + directory + fat_bytes
    with open(path, "wb") as handle:
        handle.write(bytes(header) + body)
