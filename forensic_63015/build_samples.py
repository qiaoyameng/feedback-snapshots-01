# -*- coding: utf-8 -*-
"""
Replayable sample-workbook generator for GSB1109-PERSONAL-63015.

The case asks for a small corpus that reproduces the class of failure described
in the prompt: a long unit name whose correct form is

    8208 x "A" + "甲乙"          (SST logical string #0)
    "丙公司"                      (SST logical string #1, next entry)

and a failure mode where the long name is cut at the same boundary and picks
up characters from the following record.

This script builds, using only the Python standard library and the byte kit in
``kit/biffkit.py``:

  1. ``legal_boundary_a.xls``
       Legal BIFF8 workbook.  The SST string #0 is stored COMPRESSED (one byte
       per char) for all 8208 "A"s; the SST record ends exactly after the last
       "A".  The first CONTINUE starts with the encoding flag 0x01 (switch to
       uncompressed UTF-16) and carries "甲乙", followed by the complete
       string #1 ("丙公司") in the same CONTINUE.  The deviation point from
       the reported incident (logical char offset 8208) is therefore a
       spec-legal record boundary with a legal encoding switch.

  2. ``legal_boundary_b_rt_ext.xls``
       Legal BIFF8 workbook with a DIFFERENT boundary plan: string #0 is all
       UTF-16 and is split at logical char offsets 3000 / 6000 / 8208 across
       SST + three CONTINUE records; it carries two rich-text runs (the first
       12 "A"s bold) and an fExtSt ExtRst-shaped extension whose run array
       crosses a CONTINUE on the raw (no-flag) grammar; an EXTSST bucket
       record is appended.  Visible text is identical to sample 1.

  3. ``bad_seam_bleed.xls``
       A "bad incoming" replay with the SAME boundary geometry as sample 1.
       The SST record is rebuilt with string #0 declared as 8211 chars; the
       first CONTINUE's resumed character run at the 8208 seam carries the
       UTF-16 bytes of "丙公司" (the next entry) instead of "甲乙", and the
       genuine string #1 "丙公司" follows as its own SST entry.  Stock xlrd
       2.0.2 opens it and reproduces the symptom cleanly:
           A1 = "A"*8208 + "丙公司",  A2 = "丙公司".
       The first deviating record is the first CONTINUE after SST; the byte
       sequence at its seam is byte-identical to the encoding of SST #1.

  4. ``truncated_tail.xls``
       A tail-truncated volume with the same confirmed content as sample 1.
       An alignment FORMAT record makes the Workbook stream end on a 512-byte
       CFB sector boundary; the delivered file is then cut by exactly 3 bytes,
       removing the zero high/length bytes of the worksheet EOF header (only
       the EOF code low byte 0x0A survives).  Every SST string and both
       LABELSST cells precede the cut and remain confirmed; a three-zero-byte
       in-memory repair restores a fully readable workbook.

Running:  python build_samples.py
Output:   samples/*.xls and samples/MANIFEST.json (deterministic bytes).
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys
from typing import Dict, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "kit"))

import biffkit as B  # noqa: E402

LONG_A_COUNT = 8208
FIRST_NAME = "A" * LONG_A_COUNT + "甲乙"
SECOND_NAME = "丙公司"
SHEET_NAME = "单位名录"
ORACLE = {
    "sheet": SHEET_NAME,
    "cells": {
        "A1": {"row": 0, "col": 0, "sst_index": 0, "value": FIRST_NAME},
        "A2": {"row": 1, "col": 0, "sst_index": 1, "value": SECOND_NAME},
    },
    "first_name_length": len(FIRST_NAME),
    "long_a_count": LONG_A_COUNT,
}

SAMPLES_DIR = os.path.join(HERE, "samples")


def _workbook_stream(sst_blob: bytes, extra_global_records: bytes = b"") -> bytes:
    """Assemble a minimal BIFF8 Workbook stream with one sheet.

    The BOUNDSHEET offset is patched to the absolute stream position of the
    worksheet BOF.  Returns the complete stream.
    """
    prefix = (
        B.bof_record(0x0005)
        + B.codepage_record()
        + B.window1_record()
        + B.font_record("Sans", bold=False)
        + B.font_record("Sans", bold=True)
        + B.default_xf_record()
        + extra_global_records
        + sst_blob
    )
    bs_probe = B.boundsheet_record(SHEET_NAME, 0)
    global_eof = B.eof_record()
    sheet_offset = len(prefix) + len(bs_probe) + len(global_eof)
    boundsheet = B.boundsheet_record(SHEET_NAME, sheet_offset)
    globals_blob = prefix + boundsheet + global_eof
    sheet_blob = (
        B.bof_record(0x0010)
        + B.dimensions_record(n_rows=2, n_cols=1)
        + B.labelsst_record(0, 0, xf_index=0, sst_index=0)
        + B.labelsst_record(1, 0, xf_index=0, sst_index=1)
        + B.eof_record()
    )
    return globals_blob + sheet_blob


def _write_xls(path: str, stream: bytes) -> Dict:
    xls = B.write_cfb({"Workbook": stream})
    with open(path, "wb") as handle:
        handle.write(xls)
    return {"path": path, "stream_length": len(stream), "file_size": len(xls),
            "sha256": hashlib.sha256(xls).hexdigest()}


def legal_a_sst_blob() -> bytes:
    """SST/CONTINUE byte sequence for boundary plan A (shared by the legal
    specimen and the aligned truncated specimen)."""
    sst_payload = (
        struct.pack("<II", 2, 2)                      # cstTotal, cstUnique
        + struct.pack("<H", len(FIRST_NAME))          # cch = 8210
        + bytes([0x00])                               # options: compressed
        + b"A" * LONG_A_COUNT                         # 8208 compressed A's
    )
    assert len(sst_payload) == 8 + 3 + LONG_A_COUNT
    continue_payload = (
        bytes([0x01])                                # CONTINUE flags: UTF-16
        + "甲乙".encode("utf-16-le")                  # the missing tail (4 B)
        + struct.pack("<H", len(SECOND_NAME))         # string #1 cch = 3
        + bytes([0x01])                               # string #1 options: UTF-16
        + SECOND_NAME.encode("utf-16-le")
    )
    return (
        B.record(B.REC_SST, sst_payload)
        + B.record(B.REC_CONTINUE, continue_payload)
    )


def legal_a_layout() -> Dict:
    return {
        "specimen": "legal_boundary_a",
        "boundary_plan": "compressed_A_run_then_utf16_switch_at_char_8208",
        "sst_payload_length": 8 + 3 + LONG_A_COUNT,
        "continue_payload_length": 14,
        "seam": {
            "logical_string": "SST[0]",
            "logical_char_offset": LONG_A_COUNT,
            "sst_tail_bytes": "41" * LONG_A_COUNT,
            "continue_flags": "01",
            "resumed_tail_text": "甲乙",
            "resumed_tail_hex": "3275594e",
        },
    }


def build_legal_a() -> Tuple[bytes, Dict]:
    """Boundary plan A: compressed A-run ends at SST tail; legal switch to
    UTF-16 in the first CONTINUE exactly at logical char offset 8208."""
    stream = _workbook_stream(legal_a_sst_blob())
    return stream, legal_a_layout()


def build_legal_b() -> Tuple[bytes, Dict]:
    """Boundary plan B: all-UTF16 long string split inside the A-run at
    3000/6000/8208, plus rich runs and ExtRst extension and EXTSST."""
    ext_blob = (
        struct.pack("<I", 12)                         # ExtRst-shaped cb-like prefix
        + struct.pack("<I", 0)
        + b"\x01\x00\x00\x00"
        + b"EXT\0"
    )
    assert len(ext_blob) == 16
    rt_runs = struct.pack("<HH", 1, 0) + struct.pack("<HH", 0, 12)  # bold first 12 A
    assert len(rt_runs) == 8

    header0 = (
        struct.pack("<H", len(FIRST_NAME))            # cch = 8210
        + bytes([0x0D])                               # UTF16 | rich | ext
        + struct.pack("<H", 2)                        # cRun
        + struct.pack("<i", len(ext_blob))             # cbExtRst
    )
    seg1 = ("A" * 3000).encode("utf-16-le")
    seg2 = ("A" * 3000).encode("utf-16-le")
    seg3 = ("A" * (LONG_A_COUNT - 6000)).encode("utf-16-le")  # 2208 A -> ends at 8208
    tail_jy = "甲乙".encode("utf-16-le")
    string1_body = (
        struct.pack("<H", len(SECOND_NAME))
        + bytes([0x01])
        + SECOND_NAME.encode("utf-16-le")
    )

    sst_payload = struct.pack("<II", 2, 2) + header0 + seg1
    cont1 = bytes([0x01]) + seg2
    cont2 = bytes([0x01]) + seg3
    # C3 resumes character data with 甲乙 and ends exactly after the chars;
    # the run array therefore starts raw in C4 (state-dependent CONTINUE rule).
    cont3 = bytes([0x01]) + tail_jy
    # C4: raw rich runs + ExtRst bytes + string #1 header/characters.
    cont4 = rt_runs + ext_blob + string1_body

    # Minimal synthetic ExtSST bucket table: cstTotal=2, one Bucket
    # (ib=8 -> first string starts right after the 8-byte SST counts;
    #  cFont=2; reserved=0).  xlrd does not consume EXTSST; a strict reader
    # can use it as the extended bucket index.
    extsst_payload = struct.pack("<I", 2) + struct.pack("<IHH", 8, 2, 0)

    sst_blob = (
        B.record(B.REC_SST, sst_payload)
        + B.record(B.REC_CONTINUE, cont1)
        + B.record(B.REC_CONTINUE, cont2)
        + B.record(B.REC_CONTINUE, cont3)
        + B.record(B.REC_CONTINUE, cont4)
        + B.record(B.REC_EXTSST, extsst_payload)
    )
    stream = _workbook_stream(sst_blob)
    layout = {
        "specimen": "legal_boundary_b_rt_ext",
        "boundary_plan": "utf16_splits_at_chars_3000_6000_8208_runs_and_extrst_cross_seams",
        "sst_payload_length": len(sst_payload),
        "continue_payload_lengths": [len(cont1), len(cont2), len(cont3), len(cont4)],
        "rich_runs": [{"ifont": 1, "ifirst": 0}, {"ifont": 0, "ifirst": 12}],
        "ext_rst_length": len(ext_blob),
        "extsst_payload_hex": extsst_payload.hex(),
        "seam_points_logical_chars": [3000, 6000, LONG_A_COUNT],
    }
    return stream, layout


def build_bad() -> Tuple[bytes, Dict]:
    """Bad-incoming replay sharing A's geometry; the 8208 seam carries a
    duplicate of the next entry's UTF-16 bytes (the bleed) instead of 甲乙."""
    bled_tail = SECOND_NAME.encode("utf-16-le")       # 丙公司, 6 bytes
    sst_payload = (
        struct.pack("<II", 2, 2)
        + struct.pack("<H", LONG_A_COUNT + len(SECOND_NAME))  # cch = 8211
        + bytes([0x00])
        + b"A" * LONG_A_COUNT
    )
    continue_payload = (
        bytes([0x01])
        + bled_tail                                      # wrongly carried next entry
        + struct.pack("<H", len(SECOND_NAME))
        + bytes([0x01])
        + SECOND_NAME.encode("utf-16-le")                # genuine next entry
    )
    sst_blob = (
        B.record(B.REC_SST, sst_payload)
        + B.record(B.REC_CONTINUE, continue_payload)
    )
    stream = _workbook_stream(sst_blob)
    layout = {
        "specimen": "bad_seam_bleed",
        "boundary_plan": "same_geometry_as_legal_a_seam_content_corrupted",
        "sst_payload_length": len(sst_payload),
        "continue_payload_length": len(continue_payload),
        "seam": {
            "logical_string": "SST[0]",
            "logical_char_offset": LONG_A_COUNT,
            "declared_cch": LONG_A_COUNT + len(SECOND_NAME),
            "resumed_tail_actual_text": SECOND_NAME,
            "resumed_tail_hex": bled_tail.hex(),
            "correct_tail_hex": "3275594e",
            "bleed_source": "SST[1] UTF-16LE bytes " + SECOND_NAME.encode("utf-16-le").hex(),
        },
        "xlrd_visible_expected": {"A1": "A" * LONG_A_COUNT + SECOND_NAME,
                                  "A2": SECOND_NAME},
        "verdict": "bad_incoming_seam_payload",
    }
    return stream, layout


def build_truncated(samples_dir: str) -> Dict:
    """Build the tail-truncated volume.

    The content/boundary geometry is identical to legal A.  One additional
    legitimate FORMAT record with a 241-character custom format string is
    inserted before the SST so that the Workbook stream length is an exact
    multiple of the 512-byte CFB sector (8704 = 17 * 512); consequently the CFB
    file ends exactly at the last byte of the worksheet EOF record.  Chopping
    the final 3 bytes then removes exactly the zero high/length bytes of the
    EOF header (the code low byte 0x0A survives), i.e. the delivered ``.xls``
    is itself "only a few bytes short at the end" and the BIFF walker reports
    a short 4-byte record header at the tail.
    """
    alignment_format_text = "0" * 241
    alignment_format = B.format_record(164, alignment_format_text)  # ifmt=164 custom
    aligned_stream = _workbook_stream(legal_a_sst_blob(),
                                      extra_global_records=alignment_format)
    if len(aligned_stream) % B.SECTOR_SIZE != 0:
        raise RuntimeError("alignment stream length %d is not sector aligned"
                           % len(aligned_stream))
    full_xls = B.write_cfb({"Workbook": aligned_stream})
    if len(full_xls) % B.SECTOR_SIZE != 0:
        raise RuntimeError("CFB file length %d is not sector aligned" % len(full_xls))
    removed = 3
    truncated = full_xls[:len(full_xls) - removed]
    dst = os.path.join(samples_dir, "truncated_tail.xls")
    with open(dst, "wb") as handle:
        handle.write(truncated)
    return {
        "specimen": "truncated_tail",
        "derived_from": "legal_boundary_a_content_plus_alignment_FORMAT",
        "original_file_size": len(full_xls),
        "truncated_file_size": len(truncated),
        "removed_bytes": removed,
        "removed_composition": "工作表 EOF 记录头末尾的 3 个零字节"
                               "（记录码 0x000A 的低字节 0x0A 残存为文件最后一字节）",
        "alignment": {
            "format_ifmt": 164,
            "format_text_length": len(alignment_format_text),
            "format_record_total_length": len(alignment_format),
            "aligned_workbook_stream_length": len(aligned_stream),
        },
        "surviving_tail_byte_hex": truncated[-1:].hex(),
        "sha256": hashlib.sha256(truncated).hexdigest(),
        "path": dst,
    }


def build_all(samples_dir: str = SAMPLES_DIR) -> Dict:
    os.makedirs(samples_dir, exist_ok=True)
    manifest = {"case_id": "GSB1109-PERSONAL-63015", "oracle": ORACLE, "samples": {}}

    stream_a, layout_a = build_legal_a()
    meta_a = _write_xls(os.path.join(samples_dir, "legal_boundary_a.xls"), stream_a)
    manifest["samples"]["legal_boundary_a"] = {**meta_a, **layout_a}

    stream_b, layout_b = build_legal_b()
    meta_b = _write_xls(os.path.join(samples_dir, "legal_boundary_b_rt_ext.xls"), stream_b)
    manifest["samples"]["legal_boundary_b_rt_ext"] = {**meta_b, **layout_b}

    stream_bad, layout_bad = build_bad()
    meta_bad = _write_xls(os.path.join(samples_dir, "bad_seam_bleed.xls"), stream_bad)
    manifest["samples"]["bad_seam_bleed"] = {**meta_bad, **layout_bad}

    manifest["samples"]["truncated_tail"] = build_truncated(samples_dir)

    manifest_path = os.path.join(samples_dir, "MANIFEST.json")
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    return manifest


def main() -> int:
    manifest = build_all()
    print("Wrote %d specimens to %s" % (len(manifest["samples"]), SAMPLES_DIR))
    for key, meta in manifest["samples"].items():
        print("  %-28s %8d bytes  sha256=%s" % (key, meta.get("file_size", -1),
                                                 meta["sha256"][:16]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
