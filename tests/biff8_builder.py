"""
Minimal in-memory BIFF8 (.xls) builder used by the note tests.

The real fixtures in ``tests/samples`` contain no NOTE records, and the test
environment has no network access to install a writer such as xlwt. These
helpers therefore assemble just enough of the OLE2 compound document and
BIFF8 record stream for :mod:`xlrd` to parse worksheets carrying cell
comments (NOTE + OBJ + TXO records) and merged ranges.
"""
from struct import pack

# BIFF record identifiers.
BOF = 0x0809
EOF = 0x000A
CODEPAGE = 0x0042
DATEMODE = 0x0022
BOUNDSHEET = 0x0085
DIMENSION = 0x0200
MERGEDCELLS = 0x00E5
NOTE = 0x001C
OBJ = 0x005D
TXO = 0x01B6
CONTINUE = 0x003C

FREESECT = -1
ENDOFCHAIN = -2
MASTERSECT = -4
SECTOR_SIZE = 512


def record(code, data):
    return pack('<HH', code, len(data)) + data


def bof(stream_type):
    # BIFF8: version 0x0600, stream type, build/year and four reserved words.
    return record(BOF, pack('<HHHH4H', 0x0600, stream_type, 0x1388, 1996,
                            0, 0, 0, 0))


def _latin_string(text):
    # BIFF unicode string: 16-bit char count, options byte 0 = latin-1.
    return pack('<H', len(text)) + b'\x00' + text.encode('latin-1')


def obj_record(obj_id):
    # ftCmo (ft=0x15, cb=18): object type 0x13 = comment, object id, flags.
    cmo = pack('<HHHHH', 0x15, 18, 0x13, obj_id, 0) + b'\x00' * 12
    # ftEnd marker terminates the object.
    return record(OBJ, cmo + pack('<HH', 0, 0))


def txo_record(text):
    # TXO fixed part (16 bytes); text itself lives in a CONTINUE record.
    txo = pack('<HH6sHHH', 0, 0, b'\x00' * 6, len(text), 0, 0)
    continue_data = b'\x00' + text.encode('latin-1')
    return record(TXO, txo) + record(CONTINUE, continue_data)


def note_record(rowx, colx, obj_id, author):
    data = pack('<4H', rowx, colx, 0, obj_id)
    data += _latin_string(author)
    data += b'\x00'  # undefined trailing byte tolerated by xlrd
    return record(NOTE, data)


def merged_cells_record(ranges):
    payload = pack('<H', len(ranges))
    for rlo, rhi, clo, chi in ranges:
        payload += pack('<HHHH', rlo, rhi, clo, chi)
    return record(MERGEDCELLS, payload)


def dimension_record(nrows, ncols):
    # BIFF8 DIMENSIONS (14 bytes): first/last row (signed dwords), first/last
    # col (words), two reserved bytes. xlrd reads last row from data[4:8]
    # and last col from data[10:12].
    return record(DIMENSION, pack('<iiHH2x', 0, nrows, 0, ncols))


def build_sheet(notes, merged_ranges=(), nrows=8, ncols=4):
    """
    ``notes`` is a list of ``(rowx, colx, obj_id, text)`` tuples.
    ``merged_ranges`` is a list of ``(row_lo, row_hi, col_lo, col_hi)``
    half-open ranges as produced by :attr:`xlrd.sheet.Sheet.merged_cells`.
    """
    body = bof(0x0010)
    body += dimension_record(nrows, ncols)
    if merged_ranges:
        body += merged_cells_record(merged_ranges)
    for rowx, colx, obj_id, text in notes:
        body += obj_record(obj_id)
        body += txo_record(text)
        body += note_record(rowx, colx, obj_id, 'alice')
    body += record(EOF, b'')
    return body


def _boundsheet_record(offset, name):
    name_bytes = name.encode('latin-1')
    # BIFF8 short unicode string: 1-byte length, 1-byte options (0 = latin-1).
    payload = pack('<iBB', offset, 0, 0) + pack('<BB', len(name_bytes), 0) + name_bytes
    return record(BOUNDSHEET, payload)


def build_workbook(sheets):
    """``sheets`` is a list of ``(name, notes, merged_ranges)`` tuples."""
    globals_body = bof(0x0005)
    globals_body += record(CODEPAGE, pack('<H', 1200))
    globals_body += record(DATEMODE, pack('<H', 0))
    sheet_streams = [build_sheet(notes, merges) for _, notes, merges in sheets]

    boundsheets = b''
    globals_total = len(globals_body)
    for name, _, _ in sheets:
        globals_total += len(_boundsheet_record(0, name))
    globals_total += 4  # globals EOF

    offset = globals_total
    boundsheets = b''
    for (name, _, _), stream in zip(sheets, sheet_streams):
        boundsheets += _boundsheet_record(offset, name)
        offset += len(stream)

    workbook = globals_body + boundsheets + record(EOF, b'')
    workbook += b''.join(sheet_streams)
    return workbook


def _directory_entry(name, entry_type, first_sid, size, root_did=-1):
    name_bytes = name.encode('utf-16-le') + b'\x00\x00'
    entry = name_bytes.ljust(64, b'\x00')
    entry += pack('<HBBiii', len(name_bytes), entry_type, 1, -1, -1, root_did)
    entry = entry.ljust(116, b'\x00')
    entry += pack('<ii', first_sid, size)
    return entry.ljust(128, b'\x00')


def build_compound_document(workbook_stream, stream_name='Workbook'):
    """Wrap a workbook stream in a minimal OLE2 compound document."""
    entries_per_sector = SECTOR_SIZE // 4
    workbook_sectors = (len(workbook_stream) + SECTOR_SIZE - 1) // SECTOR_SIZE
    workbook_first_sid = 2  # SAT is sector 0, directory is sector 1

    sat = [FREESECT] * entries_per_sector
    sat[0] = MASTERSECT
    sat[1] = ENDOFCHAIN
    for index in range(workbook_sectors):
        sid = workbook_first_sid + index
        sat[sid] = ENDOFCHAIN if index == workbook_sectors - 1 else sid + 1
    sat_bytes = pack('<%di' % entries_per_sector, *sat)

    root = _directory_entry('Root Entry', 5, ENDOFCHAIN, 0, root_did=1)
    workbook_entry = _directory_entry(
        stream_name, 2, workbook_first_sid, len(workbook_stream)
    )
    directory_bytes = (root + workbook_entry + b'\x00' * 128).ljust(
        SECTOR_SIZE, b'\x00'
    )

    header = b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1'
    header += b'\x00' * 16
    header += pack('<HH', 0x003E, 0x0003)
    header += b'\xFE\xFF'
    header += pack('<HH', 9, 6)          # 512-byte sectors, 64-byte short sectors
    header += b'\x00' * 6
    # Field order below matches what xlrd.compdoc reads from offset 38; the
    # layout is validated against xlrd's own parser rather than the nominal
    # CFB spec (see compdoc.CompDoc.__init__).
    header += pack('<i', 0)              # FAT sector count field
    header += pack('<i', 1)              # directory / sector field
    header += pack('<i', 1)              # first directory sector
    header += pack('<i', 0)              # transaction signature
    header += pack('<i', 0)              # mini-stream cutoff: regular sectors
    header += pack('<ii', ENDOFCHAIN, 0)
    header += pack('<ii', ENDOFCHAIN, 0)
    header += pack('<109i', *([0] + [FREESECT] * 108))
    header = header.ljust(SECTOR_SIZE, b'\x00')

    padded_workbook = workbook_stream.ljust(workbook_sectors * SECTOR_SIZE, b'\x00')
    return header + sat_bytes + directory_bytes + padded_workbook


def build_xls(sheets, stream_name='Workbook'):
    """Return the bytes of an XLS file containing the given sheets."""
    return build_compound_document(build_workbook(sheets), stream_name)
