# -*- coding: utf-8 -*-
"""Write small BIFF8 workbooks used by the inspection tests."""
import struct
from io import BytesIO


def rec(code, data):
    return struct.pack('<HH', code, len(data)) + data


def rgb_int(rgb):
    r, g, b = rgb
    return r | (g << 8) | (b << 16)


def make_book(path, sheet_name='Orders', cells=None, palette=None):
    palette = palette or {}
    cells = cells or []
    out = BytesIO()
    # globals BOF (BIFF8)
    out.write(rec(0x0809, struct.pack('<HHHHHH', 0x0600, 0x0005, 0, 0, 0, 0)))
    out.write(rec(0x0042, struct.pack('<H', 1200)))  # CODEPAGE
    out.write(rec(0x0022, struct.pack('<H', 0)))     # DATEMODE
    out.write(rec(0x00A1, struct.pack('<H', 0)))     # BUILTINFMTCOUNT
    # FONT x 5 (index 4 is dummy in xlrd)
    for name in ('Arial',):
        data = struct.pack('<HHHHHBBB', 200, 0, 0x7FFF, 400, 0, 0, 0, 0)
        data += bytes([len(name)]) + name.encode('ascii')
        out.write(rec(0x0031, data))
    # Cell XFs: 0 default, 1 fail fill, 2 pass fill, 3 note fill.
    def xf_record(pattern=0, fg=64, bg=65, style=0, parent=0):
        brdbkgcategory = pattern & 0x3F
        # pkd_type_par: style bit (bit2), parent in high 12 bits
        pkd_type_par = 0
        if style:
            pkd_type_par |= 0x0004
        pkd_type_par |= (parent & 0xFFF0)
        # border bits zero; fill pattern in high 6 bits of pkd_brdbkg2
        pkd_brdbkg2 = (brdbkgcategory << 26) & 0xFF000000
        pkd_brdbkg3 = (fg & 0x7F) | ((bg & 0x7F) << 7)
        return struct.pack('<HHHBBBBIiH', 0, 0, pkd_type_par, 0, 0, 0, 0,
                           0, pkd_brdbkg2, pkd_brdbkg3)
    # cell XF indexes: 0 default, 1 fail fill, 2 pass fill, 3 note fill
    for _unused in range(15):
        out.write(rec(0x00E0, xf_record(style=1, parent=0x0FFF)))
    out.write(rec(0x00E0, xf_record()))  # index 15, default cell xf
    out.write(rec(0x00E0, xf_record(pattern=1, fg=10, bg=65)))   # 16 fail
    out.write(rec(0x00E0, xf_record(pattern=1, fg=11, bg=65)))   # 17 pass
    out.write(rec(0x00E0, xf_record(pattern=1, fg=40, bg=65)))   # 18 note
    # PALETTE record: 56 entries, set 8+i values.
    if palette:
        colours = []
        base = [
            (0, 0, 0), (255, 255, 255), (255, 0, 0), (0, 255, 0),
            (0, 0, 255), (255, 255, 0), (255, 0, 255), (0, 255, 255),
        ]
        for i in range(56):
            colours.append(base[i % 8])
        for idx, rgb in palette.items():
            i = idx - 8
            if 0 <= i < 56:
                colours[i] = tuple(rgb)
        data = struct.pack('<H', 56) + b''.join(
            struct.pack('<I', rgb_int(rgb)) for rgb in colours)
        out.write(rec(0x0092, data))
    # BOUNDSHEET, placeholder offset patched later
    name = sheet_name
    data = struct.pack('<iBB', 0, 0, 0) + bytes([len(name)]) + b'\x00' + name.encode('ascii')
    boundsheet_pos = out.tell()
    out.write(rec(0x0085, data))
    out.write(rec(0x000A, b''))  # EOF globals
    sheet_start = out.tell()
    # worksheet BOF
    out.write(rec(0x0809, struct.pack('<HHHHHH', 0x0600, 0x0010, 0, 0, 0, 0)))
    out.write(rec(0x0200, struct.pack('<i6xH', 0, 2)))  # DIMENSIONS
    for row, col, xf, text in cells:
        if text is None:
            out.write(rec(0x0201, struct.pack('<HHH', row, col, xf)))  # BLANK
        else:
            payload = struct.pack('<HHH', row, col, xf)
            payload += struct.pack('<H', len(text))
            payload += b'\x01' + text.encode('utf-16le')
            out.write(rec(0x0204, payload))
    out.write(rec(0x000A, b''))
    raw = bytearray(out.getvalue())
    struct.pack_into('<i', raw, boundsheet_pos + 4, sheet_start)
    with open(path, 'wb') as handle:
        handle.write(raw)


if __name__ == '__main__':
    import os
    base = os.path.dirname(__file__)
    make_book(os.path.join(base, 'inspection_a_v1.xls'), cells=[
        (0, 0, 0, 'WO-1'),
        (1, 0, 0, 'ok'),
        (1, 1, 17, None),
        (2, 0, 16, 'bad'),
        (2, 1, 16, None),
        (3, 0, 18, 'note text'),
        (4, 0, 16, None),
        (5, 0, 18, None),
    ], palette={8: (0, 0, 0), 9: (255, 255, 255), 10: (255, 0, 0),
                11: (0, 128, 0), 12: (0, 0, 128), 40: (255, 204, 0)})
    make_book(os.path.join(base, 'inspection_b_v1.xls'), sheet_name='Orders', cells=[
        (0, 0, 0, 'WO-1'),
        (1, 0, 0, 'ok'),
        (1, 1, 17, None),
        (2, 0, 16, 'bad'),
        (2, 1, 16, None),
    ], palette={8: (0, 0, 0), 9: (255, 255, 255), 10: (0, 0, 255),
                11: (255, 255, 0), 12: (0, 0, 128), 40: (255, 204, 0)})
