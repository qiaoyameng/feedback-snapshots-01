# -*- coding: utf-8 -*-
"""
Seam-mutation probe for GSB1109-PERSONAL-63015.

The main diagnosis compares a corrupted-but-well-formed bad incoming specimen
against its legal twin.  This companion probe answers a separate question:
what does stock xlrd 2.0.2 do when the SST/CONTINUE seam itself is structurally
damaged (wrong continuation flags, missing flags byte, dropped tail bytes,
declared-length mismatch, tail truncation)?

Every variant is built as a raw BIFF8 Workbook stream (no OLE2 needed for the
SST logic) and read through ``xlrd.open_workbook(file_contents=...)``.  Output
is printed and, when run from the kit directory, written to
``out/seam_sweep.txt``.  This is supporting root-cause evidence: a conforming
reader raises or desynchronises on genuinely broken seams, whereas the
``bad_seam_bleed.xls`` specimen is a *consistent* table whose seam payload
carries the wrong (neighbouring) bytes - a bad incoming content record rather
than a legal boundary ambiguity.

Run:  ../.venv/bin/python seam_probe.py
"""

from __future__ import annotations

import io
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "kit"))

import biffkit as B  # noqa: E402
import xlrd  # noqa: E402

FIRST = "A" * 8208 + "甲乙"
SECOND = "丙公司"


def build_stream(sst_records, truncate_to=None):
    sst_blob = b"".join(B.record(code, payload) for code, payload in sst_records)
    name = "单位名录"
    prefix = (B.bof_record(0x0005) + B.codepage_record() + B.font_record("Sans")
              + B.default_xf_record() + sst_blob)
    boundsheet = B.boundsheet_record(name, 0)
    global_eof = B.eof_record()
    sheet_offset = len(prefix) + len(boundsheet) + len(global_eof)
    boundsheet = B.boundsheet_record(name, sheet_offset)
    globals_blob = prefix + boundsheet + global_eof
    sheet_blob = (B.bof_record(0x0010) + B.dimensions_record(2, 1)
                  + B.labelsst_record(0, 0, 0, 0)
                  + B.labelsst_record(1, 0, 0, 1) + B.eof_record())
    stream = globals_blob + sheet_blob
    return stream[:truncate_to] if truncate_to is not None else stream


def observe(stream, label, lines):
    try:
        book = xlrd.open_workbook(file_contents=stream, logfile=io.StringIO())
        sheet = book.sheet_by_index(0)
        v0 = sheet.cell_value(0, 0)
        v1 = sheet.cell_value(1, 0)
        lines.append("[%s] OPEN  A1_len=%d A1_tail=%r A2=%r"
                     % (label, len(v0), v0[-6:], v1))
    except Exception as exc:  # noqa: BLE001 - the probe records every failure class
        lines.append("[%s] RAISE %s: %s"
                     % (label, type(exc).__name__, str(exc)[:180].replace("\n", " ")))


def main():
    p0 = (struct.pack("<II", 2, 2) + struct.pack("<H", len(FIRST))
          + bytes([0x00]) + b"A" * 8208)
    c_ok = (bytes([0x01]) + "甲乙".encode("utf-16-le")
            + struct.pack("<H", 3) + bytes([0x01]) + SECOND.encode("utf-16-le"))
    c_drop_jy = (bytes([0x01]) + struct.pack("<H", 3) + bytes([0x01])
                 + SECOND.encode("utf-16-le"))
    p0_8208 = (struct.pack("<II", 2, 2) + struct.pack("<H", 8208)
               + bytes([0x00]) + b"A" * 8208)
    c_raw = ("甲乙".encode("utf-16-le") + struct.pack("<H", 3)
             + bytes([0x01]) + SECOND.encode("utf-16-le"))

    variants = {
        "legal_A_baseline": [(B.REC_SST, p0), (B.REC_CONTINUE, c_ok)],
        "continue_flags_wrong_0x00": [(B.REC_SST, p0),
                                      (B.REC_CONTINUE, b"\x00" + c_ok[1:])],
        "continue_flags_byte_missing": [(B.REC_SST, p0),
                                        (B.REC_CONTINUE, c_ok[1:])],
        "tail_jia_yi_dropped": [(B.REC_SST, p0), (B.REC_CONTINUE, c_drop_jy)],
        "cch_8208_raw_continue": [(B.REC_SST, p0_8208), (B.REC_CONTINUE, c_raw)],
        "cch_8208_flagged_continue": [(B.REC_SST, p0_8208),
                                      (B.REC_CONTINUE, b"\x01" + c_raw)],
    }

    lines = ["Seam mutation probe - xlrd %s" % xlrd.__version__, "=" * 72]
    for label, records in variants.items():
        observe(build_stream(records), label, lines)

    baseline = build_stream(variants["legal_A_baseline"])
    sst_header = baseline.find(struct.pack("<H", B.REC_SST))
    length_pos = sst_header + 2
    old_len = struct.unpack_from("<H", baseline, length_pos)[0]
    hacked = bytearray(baseline)
    struct.pack_into("<H", hacked, length_pos, old_len + 2)
    observe(bytes(hacked), "sst_declared_length_plus_2", lines)
    observe(baseline[:len(baseline) - 3], "stream_tail_chopped_3_bytes", lines)

    report = "\n".join(lines) + "\n"
    print(report)
    out_dir = os.path.join(HERE, "out")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "seam_sweep.txt"), "w", encoding="utf-8") as handle:
        handle.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
