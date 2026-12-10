# -*- coding: utf-8 -*-
"""
Reviewable diagnosis for GSB1109-PERSONAL-63015.

For every generated specimen this module:

  1. extracts the Workbook stream with the independent CFB reader in
     ``kit/biffkit.py`` and cross-checks the container with xlrd's CompDoc;
  2. walks every BIFF record with explicit truncation detection and dumps the
     record map + key hex regions to ``out/walk_<specimen>.txt``;
  3. decodes the SST/CONTINUE table with the strict spec-grammar decoder and
     keeps the per-fragment seam trace;
  4. independently maps LABELSST records to sheet cells and logical strings;
  5. reads the same files with the repository's own xlrd 2.0.2 (default and,
     for the rich-text specimen, ``formatting_info=True``);
  6. compares every logical string / visible cell against the supplied oracle
     (``8208 x "A" + "甲乙"`` then ``"丙公司"``);
  7. for the bad-incoming replay, performs a record-by-record byte diff
     against its legal twin and pins the first deviating record/offset and
     the bleed-source bytes;
  8. for the truncated volume, reports the corruption at both CFB and BIFF
     layers, enumerates the content confirmed before the cut, and replays an
     in-memory three-zero-byte repair to prove the preserved content.

Outputs:
  out/diagnosis.json      machine-readable findings
  out/diagnosis_report.md human-readable reviewable report
  out/walk_<key>.txt      record walks and hex evidence

Exit code 0 when all replay checks pass (used by tests and CI-style reruns).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import struct
import sys
import traceback
from typing import Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "kit"))

import biffkit as B  # noqa: E402
import build_samples as G  # noqa: E402

import xlrd  # noqa: E402
import xlrd.compdoc as xlcompdoc  # noqa: E402

SAMPLES_DIR = os.path.join(HERE, "samples")
OUT_DIR = os.path.join(HERE, "out")

ORACLE_STRINGS = [G.FIRST_NAME, G.SECOND_NAME]
EXPECTED_CELLS = {
    "A1": {"row": 0, "col": 0, "sst": 0, "value": G.FIRST_NAME},
    "A2": {"row": 1, "col": 0, "sst": 1, "value": G.SECOND_NAME},
}


def col_letter(col: int) -> str:
    letters = ""
    col += 1
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def a1(row: int, col: int) -> str:
    return "%s%d" % (col_letter(col), row + 1)


def sha256_file(path: str) -> str:
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Per-specimen analysis
# ---------------------------------------------------------------------------

def analyze_container(path: str, raw: bytes) -> Dict:
    info: Dict = {"file_size": len(raw), "sha256": __import__("hashlib").sha256(raw).hexdigest()}
    is_cfb = raw[:8] == B.CFB_SIGNATURE
    info["is_cfb"] = is_cfb
    if not is_cfb:
        return info
    try:
        ext = B.extract_workbook_cfb(raw)
        info["independent_cfb"] = {
            "stream_length": len(ext.stream),
            "declared_size": ext.declared_size,
            "start_sector": ext.start_sector,
            "chain_length": len(ext.chain),
            "chain": ext.chain,
            "stream_file_base": 512 + ext.start_sector * ext.sector_size,
            "physical_truncation": ext.physical_truncation,
            "stream_short_by_declared": ext.declared_size - len(ext.stream),
        }
        info["workbook_stream"] = ext.stream
    except Exception as exc:  # pragma: no cover - defensive
        info["independent_cfb_error"] = "%s: %s" % (type(exc).__name__, exc)
        info["workbook_stream"] = raw
    # Cross-check with xlrd's own CFB implementation.
    log = io.StringIO()
    try:
        comp = xlcompdoc.CompDoc(raw, logfile=log)
        located = comp.locate_named_stream("Workbook")
        mem, base, length = located
        info["xlrd_cfb"] = {
            "accepted": True,
            "base": base,
            "declared_stream_len": length,
            "mem_is_whole_file": mem is raw or mem is getattr(raw, "fileno", None),
            "warnings": [line for line in log.getvalue().splitlines() if line.strip()],
        }
    except Exception as exc:
        info["xlrd_cfb"] = {
            "accepted": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "log": log.getvalue()[-2000:],
        }
    return info


def record_table(records: List[B.Record], file_base: int) -> List[Dict]:
    table = []
    for rec in records:
        table.append({
            "code": "0x%04X" % rec.code,
            "name": rec.name,
            "stream_offset": rec.header_offset,
            "file_offset": file_base + rec.header_offset,
            "data_offset_stream": rec.data_offset,
            "length": rec.length,
            "complete": rec.complete,
        })
    return table


def independent_cell_map(records: List[B.Record], sst_texts: List[str],
                          file_base: int) -> List[Dict]:
    cells = []
    for rec in records:
        if rec.code != B.REC_LABELSST or not rec.complete or len(rec.data) < 10:
            continue
        row, col, xf_index, sst_index = struct.unpack("<HHHi", rec.data[:10])
        value = sst_texts[sst_index] if 0 <= sst_index < len(sst_texts) else None
        cells.append({
            "cell": a1(row, col),
            "row": row,
            "col": col,
            "xf_index": xf_index,
            "sst_index": sst_index,
            "value": value,
            "value_length": len(value) if value is not None else None,
            "record_stream_offset": rec.header_offset,
            "record_file_offset": file_base + rec.header_offset,
        })
    return cells


def xlrd_view(path: str, formatting_info: bool = False,
               file_contents: Optional[bytes] = None) -> Dict:
    log = io.StringIO()
    result: Dict = {"formatting_info": formatting_info}
    try:
        book = xlrd.open_workbook(
            path, logfile=log, formatting_info=formatting_info,
            file_contents=file_contents)
        sheet = book.sheet_by_index(0)
        result["opened"] = True
        result["sheet_name"] = sheet.name
        result["nrows"] = sheet.nrows
        result["ncols"] = sheet.ncols
        result["cells"] = {}
        for key, spec in EXPECTED_CELLS.items():
            value = sheet.cell_value(spec["row"], spec["col"])
            result["cells"][key] = {
                "value": value,
                "length": len(value) if isinstance(value, str) else None,
                "matches_oracle": value == spec["value"],
                "tail_repr": repr(value[-6:]) if isinstance(value, str) else repr(value),
            }
        if formatting_info:
            rich = {
                a1(k[0], k[1]): [list(run) for run in runs]
                for k, runs in sheet.rich_text_runlist_map.items()
            }
            result["rich_text_cell_runs"] = rich
            result["fonts"] = [
                {"index": f.font_index, "name": f.name, "weight": f.weight,
                 "bold": bool(f.bold)} for f in book.font_list
            ]
        result["warnings"] = [line for line in log.getvalue().splitlines() if line.strip()]
    except Exception as exc:
        result["opened"] = False
        result["error_type"] = type(exc).__name__
        result["error"] = str(exc)
        result["traceback_tail"] = traceback.format_exc()[-1200:]
        result["log_tail"] = log.getvalue()[-2000:]
        result["warnings"] = [line for line in log.getvalue().splitlines() if line.strip()]
    return result


def build_walk_dump(key: str, raw: bytes, container: Dict, records: List[B.Record],
                     trunc: Optional[Dict], sst_result: Optional[Tuple],
                     out_dir: str) -> str:
    stream = container.get("workbook_stream", raw)
    file_base = container.get("independent_cfb", {}).get("stream_file_base", 0) if container.get("is_cfb") else 0
    lines = []
    lines.append("Record walk for specimen %s" % key)
    lines.append("file=%s size=%d sha256=%s" % (container.get("file_name", key),
                                                len(raw), container.get("sha256")))
    lines.append("workbook stream length=%d file_base=%s" % (len(stream), file_base))
    if trunc:
        lines.append("TRUNCATION: %s" % json.dumps(trunc, ensure_ascii=False))
    lines.append("")
    lines.append("%-6s %-12s %8s %10s %10s %s" %
                 ("streamOff", "record", "code", "len", "fileOff", "complete"))
    for rec in records:
        lines.append("%-6d %-12s %-10s %8d %10d %s" %
                     (rec.header_offset, rec.name, "0x%04X" % rec.code,
                      rec.length, file_base + rec.header_offset, rec.complete))
    if sst_result is not None:
        strings, anomalies, trace = sst_result
        lines.append("")
        lines.append("SST decode trace:")
        for s in strings:
            lines.append("  SST[%d] declared_cch=%d options=0x%02X rich=%s ext=%s rt=%d "
                         "text_len=%d anomalies=%r" %
                         (s.index, s.declared_nchars, s.initial_options, s.rich_text,
                          s.phonetic_ext, s.rt_count, len(s.text), s.anomalies))
            for frag in s.fragments:
                shown = frag.text if len(frag.text) <= 24 else frag.text[:12] + "...<+%d chars>" % (len(frag.text) - 12)
                lines.append("      frag seg=%d rec=%s payloadOff=%d flags=%s enc=%s "
                             "chars=%d bytes=%d text=%r" %
                             (frag.segment_index, B.CODE_NAMES.get(frag.record_code, hex(frag.record_code)),
                              frag.payload_offset,
                              ("0x%02X" % frag.flags) if frag.flags is not None else "-",
                              frag.encoding, frag.nchars_taken, frag.bytes_taken, shown))
        for event in trace:
            lines.append("  SEAM %s" % json.dumps(event, ensure_ascii=False))
        if anomalies:
            lines.append("  ANOMALIES: %r" % anomalies)
    # Hex windows around the SST->CONTINUE seam for the long-string specimens.
    sst_recs = [r for r in records if r.code == B.REC_SST]
    cont_recs = [r for r in records if r.code == B.REC_CONTINUE]
    if sst_recs:
        sst = sst_recs[0]
        lines.append("")
        lines.append("Hex of SST record head (stream offset %d):" % sst.header_offset)
        lines.append(B.hexdump(stream[sst.header_offset:sst.header_offset + min(80, 4 + sst.length)],
                               offset=sst.header_offset))
        if cont_recs:
            c0 = cont_recs[0]
            window = c0.data[:48]
            lines.append("Hex of first CONTINUE payload (record at stream offset %d, "
                          "payload offset %d, length %d):" %
                          (c0.header_offset, c0.data_offset, c0.length))
            lines.append(B.hexdump(c0.data[:min(len(c0.data), 96)],
                                   offset=c0.data_offset))
    dump_path = os.path.join(out_dir, "walk_%s.txt" % key)
    with open(dump_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return dump_path


def first_oracle_deviation(text: str, expected: str) -> Dict:
    limit = min(len(text), len(expected))
    idx = 0
    while idx < limit and text[idx] == expected[idx]:
        idx += 1
    if text == expected:
        return {"matches": True}
    return {
        "matches": False,
        "first_char_offset": idx,
        "expected_char": expected[idx] if idx < len(expected) else None,
        "actual_char": text[idx] if idx < len(text) else None,
        "expected_suffix": repr(expected[idx:idx + 12]),
        "actual_suffix": repr(text[idx:idx + 12]),
        "expected_length": len(expected),
        "actual_length": len(text),
    }


def analyze_specimen(key: str, meta: Dict, samples_dir: str, out_dir: str) -> Dict:
    path = os.path.join(samples_dir, meta.get("file", key + ".xls"))
    if not os.path.exists(path):
        path = os.path.join(samples_dir, key + ".xls")
    with open(path, "rb") as handle:
        raw = handle.read()
    container = analyze_container(path, raw)
    container["file_name"] = os.path.basename(path)
    stream = container.get("workbook_stream", raw)
    file_base = container.get("independent_cfb", {}).get("stream_file_base", 0) \
        if container.get("is_cfb") else 0

    records, trunc = B.walk_records(stream)
    table = record_table(records, file_base)

    sst_rec = next((r for r in records if r.code == B.REC_SST and r.complete), None)
    cont_payloads = [r.data for r in records if r.code == B.REC_CONTINUE]
    sst_result = None
    sst_error = None
    sst_texts: List[str] = []
    if sst_rec is not None:
        try:
            sst_result = B.decode_sst_table(sst_rec.data, cont_payloads, expected_count=2)
            sst_texts = [s.text for s in sst_result[0]]
        except Exception as exc:
            sst_error = "%s: %s" % (type(exc).__name__, exc)

    cells_independent = independent_cell_map(records, sst_texts, file_base)

    xlrd_default = xlrd_view(path)
    xlrd_rt = xlrd_view(path, formatting_info=True) if key == "legal_boundary_b_rt_ext" else None

    walk_path = build_walk_dump(key, raw, container, records, trunc, sst_result, out_dir)

    result = {
        "key": key,
        "file": os.path.basename(path),
        "path": path,
        "sha256": container["sha256"],
        "file_size": len(raw),
        "container": {k: v for k, v in container.items() if k != "workbook_stream"},
        "record_count": len(records),
        "records": table,
        "truncation": trunc,
        "sst_decode_error": sst_error,
        "sst_strings": sst_texts,
        "sst_trace": [
            {
                "index": s.index,
                "declared_nchars": s.declared_nchars,
                "options": s.initial_options,
                "rich_text": s.rich_text,
                "ext": s.phonetic_ext,
                "rt_count": s.rt_count,
                "ext_size": s.ext_size,
                "text_length": len(s.text),
                "anomalies": s.anomalies,
                "fragments": [
                    {"segment": f.segment_index, "payload_offset": f.payload_offset,
                     "flags": f.flags, "encoding": f.encoding,
                     "chars": f.nchars_taken}
                    for f in s.fragments
                ],
            } for s in (sst_result[0] if sst_result else [])
        ],
        "seam_events": sst_result[2] if sst_result else [],
        "independent_cells": cells_independent,
        "xlrd_default": xlrd_default,
        "xlrd_rich": xlrd_rt,
        "walk_dump": os.path.relpath(walk_path, HERE),
    }

    # Oracle comparison for the two logical strings and the two cells.
    deviations = []
    for i, expected in enumerate(ORACLE_STRINGS):
        actual = sst_texts[i] if i < len(sst_texts) else None
        if actual is None:
            deviations.append({"logical_string": "SST[%d]" % i, "present": False})
        else:
            cmp = first_oracle_deviation(actual, expected)
            cmp["logical_string"] = "SST[%d]" % i
            cmp["present"] = True
            deviations.append(cmp)
    result["oracle_string_comparison"] = deviations

    cell_checks = []
    for cell_key, spec in EXPECTED_CELLS.items():
        ind = next((c for c in cells_independent if c["cell"] == cell_key), None)
        xl = xlrd_default.get("cells", {}).get(cell_key) if xlrd_default.get("opened") else None
        cell_checks.append({
            "cell": "%s!%s" % (G.SHEET_NAME, cell_key),
            "independent_value_matches": bool(ind and ind["value"] == spec["value"]),
            "xlrd_value_matches": bool(xl and xl["matches_oracle"]),
            "sst_index": spec["sst"],
            "record_stream_offset": ind["record_stream_offset"] if ind else None,
            "record_file_offset": ind["record_file_offset"] if ind else None,
        })
    result["cell_checks"] = cell_checks
    return result


# ---------------------------------------------------------------------------
# Cross-specimen evidence: record-level diff of bad vs legal twin
# ---------------------------------------------------------------------------

def diff_against_legal_twin(bad: Dict, legal_a: Dict, samples_dir: str) -> Dict:
    bad_stream = _stream_of(bad, samples_dir)
    good_stream = _stream_of(legal_a, samples_dir)
    base_bad = bad["container"].get("independent_cfb", {}).get("stream_file_base", 0)
    base_good = legal_a["container"].get("independent_cfb", {}).get("stream_file_base", 0)
    bad_recs, _ = B.walk_records(bad_stream)
    good_recs, _ = B.walk_records(good_stream)
    diffs = []
    pair_count = min(len(bad_recs), len(good_recs))
    first_diff = None
    seam_diff = None
    for i in range(pair_count):
        br, gr = bad_recs[i], good_recs[i]
        record_diffs = []
        if br.code != gr.code:
            record_diffs.append({"field": "code", "bad": "0x%04X" % br.code,
                                 "legal": "0x%04X" % gr.code})
        if br.length != gr.length:
            record_diffs.append({"field": "length", "bad": br.length, "legal": gr.length,
                                 "bad_header_offset": br.header_offset,
                                 "legal_header_offset": gr.header_offset})
        payload_len = min(len(br.data), len(gr.data))
        first_byte = None
        for off in range(payload_len):
            if br.data[off] != gr.data[off]:
                first_byte = off
                break
        if first_byte is None and len(br.data) != len(gr.data):
            first_byte = payload_len
        if first_byte is not None:
            # Keep the JSON evidence to a compact neighborhood around the first
            # differing byte; the full record bytes remain in the .xls samples
            # and the walk dumps / generator manifest.
            lo = max(0, first_byte - 8)
            hi = min(payload_len, first_byte + 24)
            record_diffs.append({
                "field": "payload",
                "first_payload_byte_offset": first_byte,
                "first_diff_byte_stream_offset": br.data_offset + first_byte,
                "first_diff_byte_file_offset": base_bad + br.data_offset + first_byte,
                "hex_window_payload_range": [lo, hi],
                "bad_hex_window": br.data[lo:hi].hex(),
                "legal_hex_window": gr.data[lo:hi].hex(),
                "bad_first_bytes": br.data[first_byte:first_byte + 8].hex(),
                "legal_first_bytes": gr.data[first_byte:first_byte + 8].hex(),
                "payload_length_bad": len(br.data),
                "payload_length_legal": len(gr.data),
            })
        if record_diffs:
            entry = {
                "pair_index": i,
                "record_name": br.name,
                "record_code": "0x%04X" % br.code,
                "bad_stream_offset": br.header_offset,
                "legal_stream_offset": gr.header_offset,
                "bad_file_offset": base_bad + br.header_offset,
                "legal_file_offset": base_good + gr.header_offset,
                "differences": record_diffs,
            }
            diffs.append(entry)
            if first_diff is None:
                first_diff = entry
            if br.code == B.REC_CONTINUE and seam_diff is None:
                seam_diff = entry
    # Bleed-source proof: locate the bad CONTINUE seam bytes inside the bad
    # file's own SST[1] character bytes.
    bleed_proof = None
    if bad["sst_strings"] and len(bad["sst_strings"]) >= 2:
        sst0 = bad["sst_strings"][0]
        sst1_bytes = G.SECOND_NAME.encode("utf-16-le")
        seam = G.SECOND_NAME.encode("utf-16-le")
        bad_cont = next((r for r in bad_recs if r.code == B.REC_CONTINUE), None)
        if bad_cont is not None:
            idx = bad_cont.data.find(seam, 1)
            genuine = bad_cont.data.rfind(sst1_bytes)
            bleed_proof = {
                "seam_bytes_hex": seam.hex(),
                "seam_decodes_as": G.SECOND_NAME,
                "occurrence_in_first_continue_payload_offset": idx,
                "genuine_sst1_char_bytes_in_same_continue_offset": genuine,
                "identical_byte_sequences": idx >= 0 and genuine >= 0 and idx != genuine
                and bad_cont.data[idx:idx + len(seam)] == bad_cont.data[genuine:genuine + len(sst1_bytes)],
            }
    return {"paired_records": pair_count, "record_diffs": diffs,
            "first_diff_record": first_diff, "first_seam_record": seam_diff,
            "bleed_source_proof": bleed_proof}


def _stream_of(spec: Dict, samples_dir: str) -> bytes:
    path = spec["path"]
    raw = open(path, "rb").read()
    ext = B.extract_workbook_cfb(raw)
    return ext.stream


def truncated_repair_replay(trunc: Dict, samples_dir: str) -> Dict:
    path = trunc["path"]
    raw = open(path, "rb").read()
    ext = B.extract_workbook_cfb(raw)
    available = ext.stream
    sst_texts = _decode_available_sst(available)
    walker_records, trunc_info = B.walk_records(available)
    confirmed = independent_cell_map(walker_records, sst_texts,
                                     ext and (512 + ext.start_sector * ext.sector_size) or 0)
    # The walker reports a 1-byte remnant of the 4-byte EOF header (0x0A).
    missing = 4 - trunc_info["available"] if trunc_info and trunc_info["kind"] == "short_record_header" else 0
    repair_bytes = raw + b"\x00" * missing
    xl_repaired = xlrd_view(path, file_contents=repair_bytes)
    return {
        "physical_file_size": len(raw),
        "cfb_declared_stream_size": ext.declared_size,
        "recovered_stream_size": len(available),
        "stream_short_by": ext.declared_size - len(available),
        "walker_truncation": trunc_info,
        "available_sst_strings": sst_texts,
        "confirmed_cells_before_cut": confirmed,
        "missing_trailing_header_bytes_appended": missing,
        "repair_replay_xlrd": {
            "opened": xl_repaired["opened"],
            "A1_matches_oracle": xl_repaired.get("cells", {}).get("A1", {}).get("matches_oracle"),
            "A2_matches_oracle": xl_repaired.get("cells", {}).get("A2", {}).get("matches_oracle"),
            "error": xl_repaired.get("error"),
        },
        "xlrd_native_attempt": trunc.get("_xlrd_native", {}),
    }


def _decode_available_sst(stream: bytes) -> List[str]:
    records, _ = B.walk_records(stream)
    sst = next((r for r in records if r.code == B.REC_SST and r.complete), None)
    if sst is None:
        return []
    conts = [r.data for r in records if r.code == B.REC_CONTINUE]
    try:
        strings, _, _ = B.decode_sst_table(sst.data, conts, expected_count=2)
        return [s.text for s in strings]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

def run_diagnosis(samples_dir: str = SAMPLES_DIR, out_dir: str = OUT_DIR) -> Dict:
    os.makedirs(out_dir, exist_ok=True)
    manifest_path = os.path.join(samples_dir, "MANIFEST.json")
    manifest = json.load(open(manifest_path, encoding="utf-8")) if os.path.exists(manifest_path) else {}
    meta_samples = manifest.get("samples", {})

    results: Dict[str, Dict] = {}
    for key in ["legal_boundary_a", "legal_boundary_b_rt_ext", "bad_seam_bleed", "truncated_tail"]:
        meta = dict(meta_samples.get(key, {}))
        meta.setdefault("file", key + ".xls")
        results[key] = analyze_specimen(key, meta, samples_dir, out_dir)

    # Native xlrd attempt on the truncated file (captured inside analyze already
    # as xlrd_default; keep a dedicated summary).
    results["truncated_tail"]["_xlrd_native"] = results["truncated_tail"]["xlrd_default"]
    results["truncated_tail"]["truncation_meta"] = meta_samples.get("truncated_tail", {})
    repair = truncated_repair_replay(results["truncated_tail"], samples_dir)
    results["truncated_tail"]["repair_replay"] = repair

    twin_diff = diff_against_legal_twin(results["bad_seam_bleed"],
                                        results["legal_boundary_a"], samples_dir)
    results["bad_seam_bleed"]["twin_diff"] = twin_diff

    # Cross-boundary visible-text equivalence of the two legal volumes.
    a = results["legal_boundary_a"]["xlrd_default"].get("cells", {})
    b = results["legal_boundary_b_rt_ext"]["xlrd_default"].get("cells", {})
    equivalence = {
        "A1_equal": a.get("A1", {}).get("value") == b.get("A1", {}).get("value") == G.FIRST_NAME,
        "A2_equal": a.get("A2", {}).get("value") == b.get("A2", {}).get("value") == G.SECOND_NAME,
        "independent_decoders_equal":
            results["legal_boundary_a"]["sst_strings"] == results["legal_boundary_b_rt_ext"]["sst_strings"]
            == ORACLE_STRINGS,
        "boundary_plans": [
            meta_samples.get("legal_boundary_a", {}).get("boundary_plan"),
            meta_samples.get("legal_boundary_b_rt_ext", {}).get("boundary_plan"),
        ],
    }
    results["cross_boundary_equivalence"] = equivalence

    checks = build_checks(results, twin_diff, repair, equivalence)
    report = {"case_id": "GSB1109-PERSONAL-63015",
              "oracle": manifest.get("oracle", {"first_name": G.FIRST_NAME,
                                                 "second_name": G.SECOND_NAME}),
              "results": results, "checks": checks}

    json_path = os.path.join(out_dir, "diagnosis.json")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")

    md_path = os.path.join(HERE, "DIAGNOSIS.md")
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(report))
    return report


def build_checks(results: Dict, twin_diff: Dict, repair: Dict, equiv: Dict) -> List[Dict]:
    checks: List[Dict] = []

    def add(name: str, passed: bool, evidence: str):
        checks.append({"name": name, "passed": bool(passed), "evidence": evidence})

    a = results["legal_boundary_a"]
    b = results["legal_boundary_b_rt_ext"]
    bad = results["bad_seam_bleed"]
    trunc = results["truncated_tail"]

    add("legal_A_opens_in_xlrd_and_matches_oracle",
        a["xlrd_default"].get("opened") and all(c["xlrd_value_matches"] for c in a["cell_checks"]),
        "xlrd %s read %s" % (xlrd.__version__,
                             {k: v.get("matches_oracle") for k, v in a["xlrd_default"].get("cells", {}).items()}))
    add("legal_A_independent_sst_matches_oracle",
        a["sst_strings"] == ORACLE_STRINGS and not a["sst_decode_error"],
        "SST[0] len=%d tail=%r" % (len(a["sst_strings"][0]), a["sst_strings"][0][-4:]))
    add("legal_B_opens_and_matches_oracle_at_different_boundaries",
        b["xlrd_default"].get("opened") and all(c["xlrd_value_matches"] for c in b["cell_checks"]),
        "boundary plans differ; xlrd cells match")
    add("legal_B_rich_runs_and_extension_present",
        b["xlrd_rich"] and b["xlrd_rich"].get("rich_text_cell_runs", {}).get("A1") == [[1, 0], [0, 12]],
        "cell rich runs=%s" % (b["xlrd_rich"] or {}).get("rich_text_cell_runs"))
    add("legal_pair_visible_text_identical",
        equiv["A1_equal"] and equiv["A2_equal"] and equiv["independent_decoders_equal"],
        "A1/A2 equal across boundary plans and both decoders")
    dev0 = next((d for d in bad["oracle_string_comparison"] if d.get("logical_string") == "SST[0]"), {})
    add("bad_replay_reproduces_symptom_in_stock_xlrd",
        bad["xlrd_default"].get("opened")
        and bad["xlrd_default"]["cells"]["A1"]["value"] == G.FIRST_NAME[:LONG] + G.SECOND_NAME
        and bad["xlrd_default"]["cells"]["A2"]["matches_oracle"],
        "xlrd A1 tail=%s" % bad["xlrd_default"]["cells"]["A1"].get("tail_repr"))
    add("bad_first_deviation_at_logical_offset_8208",
        dev0.get("first_char_offset") == G.LONG_A_COUNT
        and dev0.get("actual_suffix", "").startswith("'丙公司"),
        "first mismatch char offset=%s expected=%s actual=%s" %
        (dev0.get("first_char_offset"), dev0.get("expected_suffix"), dev0.get("actual_suffix")))
    first_diff = twin_diff.get("first_diff_record") or {}
    seam_record = twin_diff.get("first_seam_record") or {}
    sst_payload_diff = next((d for d in first_diff.get("differences", [])
                             if d.get("field") == "payload"), {})
    seam_payload_diff = next((d for d in seam_record.get("differences", [])
                              if d.get("field") == "payload"), {})
    add("bad_earliest_byte_divergence_is_SST_cch",
        first_diff.get("record_name") == "SST"
        and sst_payload_diff.get("first_payload_byte_offset") == 8
        and sst_payload_diff.get("bad_first_bytes", "").startswith("1320")
        and sst_payload_diff.get("legal_first_bytes", "").startswith("1220"),
        "SST record streamOff=%s cch byte streamOff=%s: bad %s vs legal %s" %
        (first_diff.get("bad_stream_offset"),
         sst_payload_diff.get("first_diff_byte_stream_offset"),
         sst_payload_diff.get("bad_first_bytes", "")[:4],
         sst_payload_diff.get("legal_first_bytes", "")[:4]))
    add("bad_root_cause_seam_record_is_first_CONTINUE",
        seam_record.get("record_name") == "CONTINUE"
        and seam_payload_diff.get("first_payload_byte_offset") == 1
        and seam_payload_diff.get("bad_first_bytes", "").startswith("194e6c51")
        and seam_payload_diff.get("legal_first_bytes", "").startswith("3275594e"),
        "first CONTINUE streamOff=%s fileOff=%s; seam payload byte streamOff=%s: "
        "bad %s vs legal %s" %
        (seam_record.get("bad_stream_offset"), seam_record.get("bad_file_offset"),
         seam_payload_diff.get("first_diff_byte_stream_offset"),
         seam_payload_diff.get("bad_first_bytes", "")[:8],
         seam_payload_diff.get("legal_first_bytes", "")[:8]))
    proof = twin_diff.get("bleed_source_proof") or {}
    add("bad_seam_bytes_are_the_next_entry_bytes",
        proof.get("identical_byte_sequences") is True,
        json.dumps(proof, ensure_ascii=False))
    add("truncated_file_reported_corrupt_by_native_xlrd",
        trunc["xlrd_default"].get("opened") is False
        and trunc["xlrd_default"].get("error_type") in ("error", "struct.error", "CompDocError", "XLRDError"),
        "%s: %s" % (trunc["xlrd_default"].get("error_type"),
                    trunc["xlrd_default"].get("error", "")[:120]))
    confirmed = repair.get("confirmed_cells_before_cut", [])
    trunc_sst_ok = repair.get("available_sst_strings") == ORACLE_STRINGS
    add("truncated_confirmed_content_preserved",
        len(confirmed) == 2
        and any(c["cell"] == "A1" and c["sst_index"] == 0 for c in confirmed)
        and any(c["cell"] == "A2" and c["sst_index"] == 1 for c in confirmed)
        and trunc_sst_ok,
        "confirmed LABELSST=%s; recovered SST matches oracle=%s" %
        ([(c["cell"], c["sst_index"], c["record_stream_offset"]) for c in confirmed],
         trunc_sst_ok))
    add("truncated_inmemory_repair_recovers_oracle",
        repair["repair_replay_xlrd"].get("opened")
        and repair["repair_replay_xlrd"].get("A1_matches_oracle")
        and repair["repair_replay_xlrd"].get("A2_matches_oracle"),
        "appended %d missing header bytes; repair replay matches" %
        repair.get("missing_trailing_header_bytes_appended"))
    return checks


LONG = G.LONG_A_COUNT


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

def _fmt_offset(value) -> str:
    return "`%s`" % value if value is not None else "-"


def render_markdown(report: Dict) -> str:
    r = report["results"]
    bad = r["bad_seam_bleed"]
    legal_a = r["legal_boundary_a"]
    legal_b = r["legal_boundary_b_rt_ext"]
    trunc = r["truncated_tail"]
    twin = bad.get("twin_diff", {})
    first_diff = twin.get("first_diff_record") or {}
    seam_diff = twin.get("first_seam_record") or {}
    proof = twin.get("bleed_source_proof") or {}
    repair = trunc.get("repair_replay", {})
    equiv = r["cross_boundary_equivalence"]
    checks = report["checks"]
    passed = sum(1 for c in checks if c["passed"])

    lines: List[str] = []
    add = lines.append

    add("# 诊断报告 GSB1109-PERSONAL-63015")
    add("")
    add("主题：旧 XLS 长单位名在同一记录边界截断并错带相邻条目字符——可重放样卷与根因证据。")
    add("")
    add("## 结论（针对本批样卷可重现的情况）")
    add("")
    add("- 最早不一致的逻辑字符串是 SST 共享串表第 `0` 条，即工作表 `%s` 的 **A1** 单元格；"
        "正确值为 `%d` 个 `A` 后接「甲乙」（共 %d 字符），下一条 SST[1]/A2 为「丙公司」。"
        % (G.SHEET_NAME, G.LONG_A_COUNT, len(G.FIRST_NAME)))
    dev0 = next(d for d in bad["oracle_string_comparison"] if d.get("logical_string") == "SST[0]")
    add("- 坏来件重放卷 `bad_seam_bleed.xls` 中，xlrd %s 干净复现症状：A1 读成 `%d` 个 `A` 后接「丙公司」"
        "（首处字符偏差在逻辑偏移 **%d**，恰为 8208 个 A 结束、「甲乙」应开始的同一位置），A2 仍为「丙公司」。"
        % (xlrd.__version__, G.LONG_A_COUNT, dev0.get("first_char_offset")))
    sst_cch_diff = next((d for d in first_diff.get("differences", [])
                         if d.get("field") == "payload"), {})
    seam_payload_diff = next((d for d in seam_diff.get("differences", [])
                              if d.get("field") == "payload"), {})
    add("- 记录顺序上**最早的字节差异**在 SST 记录（`0x00FC`，流偏移 `%s`/文件偏移 `%s`）内 "
        "SST[0] 的 `cch` 字段（payload 偏移 8，绝对流字节偏移 `%s`）：合法卷 `12 20`=8210，坏卷 `13 20`=8211；"
        "这是为容纳串入的 3 个字符而做的长度调整。"
        % (first_diff.get("bad_stream_offset"), first_diff.get("bad_file_offset"),
           sst_cch_diff.get("first_diff_byte_stream_offset")))
    add("- 语义上**首个发生串字偏差的实际记录是 SST 之后的第一个 CONTINUE 记录**（`0x003C`，"
        "记录头流偏移 `%s`、文件绝对偏移 `%s`；接缝首字节差异在 payload 偏移 1、流字节偏移 `%s`）："
        "该处恢复字符段在合法卷为 `%s`（「甲乙」），坏卷为 `%s`（「丙公司」的 UTF-16LE），"
        "且坏卷该 6 字节与其自身 SST[1] 字符字节（同一 CONTINUE payload 偏移 10）逐字节相同（%s）。"
        % (seam_diff.get("bad_stream_offset"), seam_diff.get("bad_file_offset"),
           seam_payload_diff.get("first_diff_byte_stream_offset"),
           seam_payload_diff.get("legal_first_bytes", "")[:8],
           seam_payload_diff.get("bad_first_bytes", "")[:12],
           "证实为相邻条目字节串入" if proof.get("identical_byte_sequences") else "未能证实"))
    add("- 定性：**该处的记录边界布局是合法布局，坏的是来件接缝载荷**。两份合法卷在不同记录边界"
        "（A：8208 处压缩→UTF-16 合法切换；B：UTF-16 在 3000/6000/8208 内部切分并含富文本 run 与 ExtRst/EXTSST）"
        "下，经独立解码器与 xlrd 读出的可见文本完全一致且等于神谕值；因此 8208 截断点本身不能解释串字，"
        "症状来自接缝处被错链/覆盖的相邻记录字节（坏来件）。")
    trunc_meta = trunc.get("truncation_meta", {})
    add("- `truncated_tail.xls` 明确判定为**损坏卷**：交付文件仅比完整对齐卷少 `%d` 字节"
        "（%s），xlrd 原生打开抛 `%s: %s`；但截断点之前的 SST[0]/SST[1] "
        "与 `单位名录!A1/A2` 两条 LABELSST 均完整确证，向内存补回 3 个缺失零字节后 xlrd 即读出全部神谕内容。"
        % (_removed_bytes(trunc),
           trunc_meta.get("removed_composition", "末尾记录字节缺失"),
           trunc["xlrd_default"].get("error_type"),
           (trunc["xlrd_default"].get("error") or "")[:80]))
    add("")
    add("## 样卷清单（均可由 `build_samples.py` 确定性重建）")
    add("")
    add("| 文件 | 大小 | SHA-256(前16) | 边界/内容设计 | xlrd 结果 |")
    add("|---|---:|---|---|---|")
    plan_desc = {
        "legal_boundary_a": "边界在字符8208；压缩A段后 CONTINUE 标志 0x01 切 UTF-16 接「甲乙」，同记录含 SST[1]",
        "legal_boundary_b_rt_ext": "UTF-16 在 3000/6000/8208 切三条 CONTINUE；2 个富文本 run；ExtRst 跨原始边界；附 EXTSST",
        "bad_seam_bleed": "与 A 同几何；8208 接缝恢复段被替换为「丙公司」字节并保留真 SST[1]",
        "truncated_tail": "与 A 同内容；经对齐 FORMAT 使流止于 512 边界后，文件末尾仅截 %d 字节（EOF 头残 0x0A）"
                          % _removed_bytes(trunc),
    }
    xlrd_summary = {
        "legal_boundary_a": "打开，A1/A2 全对",
        "legal_boundary_b_rt_ext": "打开，A1/A2 全对；A1 富文本 run=%s" %
                                   (legal_b["xlrd_rich"] or {}).get("rich_text_cell_runs", {}).get("A1"),
        "bad_seam_bleed": "打开并复现症状 A1 尾=%s" % bad["xlrd_default"]["cells"]["A1"].get("tail_repr"),
        "truncated_tail": "xlrd 抛 %s（损坏）" % trunc["xlrd_default"].get("error_type"),
    }
    for key in ["legal_boundary_a", "legal_boundary_b_rt_ext", "bad_seam_bleed", "truncated_tail"]:
        res = r[key]
        add("| `samples/%s.xls` | %d | `%s` | %s | %s |" %
            (key, res["file_size"], res["sha256"][:16], plan_desc[key], xlrd_summary[key]))
    add("")
    add("机器可读清单与全部偏移见 `samples/MANIFEST.json`；逐记录十六进制证据见 "
        "`out/walk_<specimen>.txt` 与 `out/diagnosis.json`。")
    add("")
    add("## 最早不一致的逻辑字符串与受影响单元格")
    add("")
    add("- 逻辑串顺序即 SST 索引：`SST[0] = %s…`（8208×A+甲乙，8210 字符），`SST[1] = 丙公司`。"
        % ("A" * 20))
    add("- 坏来件卷 `bad_seam_bleed.xls` 中，引用 `SST[0]` 的源单元格为 **`%s!A1`**（row=0,col=0，"
        "LABELSST 记录头流偏移 `%s` / 文件绝对偏移 `%s`）；`%s!A2` 引用 `SST[1]`"
        "（流偏移 `%s` / 文件偏移 `%s`）。"
        % (G.SHEET_NAME,
           _cell_off(bad, "A1", "record_stream_offset"),
           _cell_off(bad, "A1", "record_file_offset"),
           G.SHEET_NAME,
           _cell_off(bad, "A2", "record_stream_offset"),
           _cell_off(bad, "A2", "record_file_offset")))
    add("- 合法孪生卷 `legal_boundary_a.xls` 的同一逻辑单元格 LABELSST 位于流偏移 `%s`/`%s`（A1）与 `%s`/`%s`（A2）；"
        "坏卷首个 CONTINUE 长 2 字节，其后记录顺移 +2，属同一布局几何下的派生偏移。"
        % (_cell_off(legal_a, "A1", "record_stream_offset"),
           _cell_off(legal_a, "A1", "record_file_offset"),
           _cell_off(legal_a, "A2", "record_stream_offset"),
           _cell_off(legal_a, "A2", "record_file_offset")))
    add("- 对坏卷的独立严格解码与 xlrd 一致：`SST[0]` 首处偏差在字符偏移 8208；"
        "故最早不一致的逻辑字符串是 **SST[0]**，受影响源单元格是 **`%s!A1`**，"
        "首个把错字带入逻辑串的实际记录是其后的第一个 CONTINUE（偏移见下节）。" % G.SHEET_NAME)
    add("")
    add("## 合法布局的对照证据（两种不同记录边界，可见文本一致）")
    add("")
    add("| 检查 | 卷 A | 卷 B |")
    add("|---|---|---|")
    add("| SST 物理记录 | SST + 1 CONTINUE | SST + 4 CONTINUE + EXTSST |")
    add("| 8208 点的处理 | 压缩段恰止于 SST 尾；CONTINUE 首字节 `01` 合法切换 UTF-16 接甲乙 | "
        "UTF-16 段在 8208 处由 C2→C3 切分，C3 以 `01` 续「甲乙」 |")
    add("| 独立解码器 SST[0] | 匹配神谕（%d 字符） | 匹配神谕（%d 字符） |" %
        (len(legal_a["sst_strings"][0]), len(legal_b["sst_strings"][0])))
    add("| xlrd 2.0.2 A1/A2 | 均匹配 | 均匹配 |")
    add("| 富文本/扩展 | 无 | A1 run=`[[1,0],[0,12]]`（前12个A加粗，字体1）；fExtSt ExtRst 16 字节；run 数组跨 CONTINUE 按无标志原始语法读取 |")
    add("")
    add("跨边界等价性检查：A1 一致=%s；A2 一致=%s；两套解码器均等于神谕=%s。"
        % (equiv["A1_equal"], equiv["A2_equal"], equiv["independent_decoders_equal"]))
    add("")
    add("## 首个偏差记录与根因字节（坏卷 vs 合法孪生）")
    add("")
    add("两份卷由同一生成器按同一前缀与边界几何产出，逐记录按序配对（共 %d 对）。"
        "差异共 %d 处记录，其中 BOUNDSHEET 的 4 字节 sheet 偏移因坏 CONTINUE 长 2 字节而顺移 +2，属派生指针变化。"
        % (twin.get("paired_records"), len(twin.get("record_diffs", []))))
    add("")
    add("**(1) 记录顺序最早的字节差异 —— SST 的 cch 字段**：`%s`，配对序号 %s；"
        "记录头坏/合法流偏移均为 `%s`（文件偏移 `%s`）；payload 首差异在偏移 `%s`（绝对流字节 `%s`）。"
        % (first_diff.get("record_name"), first_diff.get("pair_index"),
           first_diff.get("bad_stream_offset"), first_diff.get("bad_file_offset"),
           sst_cch_diff.get("first_payload_byte_offset"),
           sst_cch_diff.get("first_diff_byte_stream_offset")))
    add("")
    add("**(2) 根因接缝记录 —— 第一个 CONTINUE**：`%s`，配对序号 %s；"
        "记录头流偏移 `%s`（文件偏移 `%s`），长度坏=%s/合法=%s；payload 首差异偏移 `%s`（绝对流字节 `%s`）。"
        % (seam_diff.get("record_name"), seam_diff.get("pair_index"),
           seam_diff.get("bad_stream_offset"), seam_diff.get("bad_file_offset"),
           _diff_len(seam_diff, "bad"), _diff_len(seam_diff, "legal"),
           seam_payload_diff.get("first_payload_byte_offset"),
           seam_payload_diff.get("first_diff_byte_stream_offset")))
    add("")
    for d in twin.get("record_diffs", []):
        add("- 配对 #%s `%s`（坏流偏移 %s / 合法 %s）：" %
            (d["pair_index"], d["record_name"], d["bad_stream_offset"], d["legal_stream_offset"]))
        for diff in d["differences"]:
            if diff["field"] == "payload":
                add("  - payload 首差异字节偏移 `%s`（绝对流 `%s`）：坏 `%s…` vs 合法 `%s…`"
                    % (diff["first_payload_byte_offset"],
                       diff.get("first_diff_byte_stream_offset"),
                       diff["bad_first_bytes"], diff["legal_first_bytes"]))
                add("  - 坏窗口 `%s`" % diff["bad_hex_window"][:160])
                add("  - 法窗口 `%s`" % diff["legal_hex_window"][:160])
            else:
                add("  - 字段 %s：坏=%s 合法=%s" % (diff["field"], diff.get("bad"), diff.get("legal")))
    add("")
    add("出血源证据：坏卷第一个 CONTINUE 中，接缝恢复段字节 `%s` 在其 payload 偏移 `%s`，"
        "而该卷真正的 SST[1]「丙公司」字符字节位于同一 payload 偏移 `%s`，两段完全相同=%s。"
        % (proof.get("seam_bytes_hex"), proof.get("occurrence_in_first_continue_payload_offset"),
           proof.get("genuine_sst1_char_bytes_in_same_continue_offset"),
           proof.get("identical_byte_sequences")))
    add("")
    add("根因链：SST 头声明的串长/选项与物理分段必须满足 CONTINUE 的状态相关语法"
        "（续字符数据时 CONTINUE 首字节为编码标志；run 数组与 ExtRst 跨段为原始字节）。"
        "合法 A/B 证明该语法在 8208 接缝处可被正确重放；坏卷在同一语法位置放入了属于 SST[1] 的字节，"
        "严格解码器与 xlrd 都按表内声明如实得到串字污染——这是**来件数据损坏/接缝错链**，"
        "而非 BIFF 记录边界的合法行为，也不是 xlrd 的边界解析缺陷（本仓 xlrd 2.0.2 对全部合法布局读数正确；"
        "对任意越界/缺标志/长度失真的畸形接缝则抛 IndexError/struct.error，"
        "探测与完整输出见 `seam_probe.py` 与 `out/seam_sweep.txt`）。")
    add("")
    add("## 末尾少字节卷的损坏报告与内容保全")
    add("")
    if trunc_meta:
        alignment = trunc_meta.get("alignment") or {}
        add("- 来件元数据：原完整文件 `%s` 字节，截断卷 `%s` 字节，移除 `%s` 字节；%s"
            % (trunc_meta.get("original_file_size"), trunc_meta.get("truncated_file_size"),
               trunc_meta.get("removed_bytes"), trunc_meta.get("removed_composition")))
        if alignment:
            add("- 对齐构造：自定义 FORMAT(ifmt=%s, 格式文本 %s 字符, 记录 %s 字节) 使 Workbook 流为 "
                "%s 字节（512 的整数倍），因此文件物理尾即工作表 EOF 尾，截 3 字节精确落在 EOF 记录头。"
                % (alignment.get("format_ifmt"), alignment.get("format_text_length"),
                   alignment.get("format_record_total_length"),
                   alignment.get("aligned_workbook_stream_length")))
    wt = trunc["container"].get("independent_cfb", {})
    add("- 物理文件 %d 字节，非 512 扇区整数倍（CFB 层告警：%s）；目录声明 Workbook 流 %d 字节，"
        "独立提取仅得 %d 字节（短 %d）。"
        % (trunc["file_size"], json.dumps(wt.get("physical_truncation"), ensure_ascii=False),
           wt.get("declared_size"), wt.get("stream_length"), wt.get("stream_short_by_declared")))
    tw = trunc.get("truncation") or repair.get("walker_truncation")
    add("- BIFF 层首处损坏：%s" % json.dumps(tw, ensure_ascii=False))
    add("- xlrd 原生结果：`opened=%s`，`%s: %s`；捕获 CFB 告警 `%s`。"
        % (trunc["xlrd_default"].get("opened"), trunc["xlrd_default"].get("error_type"),
           (trunc["xlrd_default"].get("error") or "")[:100],
           (trunc["xlrd_default"].get("warnings") or [""])[0][:120]))
    add("- 截断前确证内容（独立记录遍历）：")
    for c in repair.get("confirmed_cells_before_cut", []):
        add("  - `%s!%s`：LABELSST 流偏移 `%s` → SST[%d]，值长度 %d，与神谕一致=%s"
            % (G.SHEET_NAME, c["cell"], c["record_stream_offset"], c["sst_index"],
               c["value_length"], c["value"] == EXPECTED_CELLS[c["cell"]]["value"]))
    add("- 修复重放：在文件尾内存补 `%d` 个零字节（补全残存 `0x0A` 所在 EOF 头缺失的 3 字节）后，"
        "xlrd 打开成功，A1 匹配=%s、A2 匹配=%s。"
        % (repair.get("missing_trailing_header_bytes_appended"),
           repair["repair_replay_xlrd"].get("A1_matches_oracle"),
           repair["repair_replay_xlrd"].get("A2_matches_oracle")))
    add("")
    add("## 复核方法（可重放）")
    add("")
    add("```sh")
    add("cd forensic_63015")
    add("../.venv/bin/python build_samples.py     # 确定性重建 samples/*.xls 与 MANIFEST.json")
    add("../.venv/bin/python diagnose.py --check   # 生成 out/diagnosis.json 与本报告并执行断言")
    add("../.venv/bin/python -m pytest ../tests/test_forensic_63015.py -q   # 测试套件内回放")
    add("```")
    add("")
    add("也可用仓库自带命令直接读数：")
    add("")
    add("```sh")
    add("../.venv/bin/python - <<'PY'")
    add("import xlrd")
    add("for f in ['legal_boundary_a','legal_boundary_b_rt_ext','bad_seam_bleed']:")
    add("    bk = xlrd.open_workbook('samples/%s.xls' % f)")
    add("    sh = bk.sheet_by_index(0)")
    add("    v = sh.cell_value(0,0)")
    add("    print(f, len(v), v[:3], v[-4:], repr(sh.cell_value(1,0)))")
    add("PY")
    add("```")
    add("")
    add("## 自检断言结果")
    add("")
    add("| 检查 | 结果 | 证据 |")
    add("|---|---|---|")
    for c in checks:
        add("| %s | %s | %s |" % (c["name"], "PASS" if c["passed"] else "FAIL",
                                  str(c["evidence"]).replace("|", "\\|")[:220]))
    add("")
    add("## 范围声明")
    add("")
    add("本诊断的结论严格针对本目录样卷中可字节级重放的四种布局/损坏；未访问也不推断工作区之外"
        "那份原始旧 XLS 的私有字节。样卷由 `build_samples.py` 以固定神谕常量确定性生成，"
        "任何人可用上述命令重建并复核全部偏移、十六进制证据与阅读器读数。")
    add("")
    return "\n".join(lines) + "\n"


def _removed_bytes(trunc: Dict) -> int:
    return trunc.get("truncation_meta", {}).get("removed_bytes", 0) if isinstance(trunc, dict) else 0


def _diff_len(entry: Dict, side: str) -> str:
    for diff in entry.get("differences", []):
        if diff.get("field") == "length":
            return str(diff.get(side))
    return "same"


def _cell_off(res: Dict, cell: str, field: str):
    check = next((c for c in res.get("cell_checks", []) if c["cell"].endswith("!" + cell)), None)
    return check.get(field) if check else None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GSB1109-PERSONAL-63015 forensic diagnosis")
    parser.add_argument("--samples-dir", default=SAMPLES_DIR)
    parser.add_argument("--out-dir", default=OUT_DIR)
    parser.add_argument("--check", action="store_true", help="exit non-zero if any replay check fails")
    args = parser.parse_args(argv)
    report = run_diagnosis(args.samples_dir, args.out_dir)
    failed = [c for c in report["checks"] if not c["passed"]]
    print("Diagnosis written to %s" % os.path.join(args.out_dir, "diagnosis.json"))
    print("Report written to %s" % os.path.join(HERE, "DIAGNOSIS.md"))
    for c in report["checks"]:
        print("[%s] %s" % ("PASS" if c["passed"] else "FAIL", c["name"]))
    if args.check and failed:
        print("%d check(s) failed" % len(failed), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
