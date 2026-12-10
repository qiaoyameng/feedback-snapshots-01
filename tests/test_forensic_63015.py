# -*- coding: utf-8 -*-
"""
Replay tests for the GSB1109-PERSONAL-63015 forensic sample kit.

These tests exercise the deliverables under ``forensic_63015/``:

  * the four shipped ``.xls`` specimens open with the repository's own xlrd
    and behave exactly as diagnosed (two legal boundary layouts share one
    visible oracle, the bad seam reproduces the bleed, the tail-truncated
    volume is corrupt but keeps its confirmed content);
  * ``build_samples.build_all`` + ``diagnose.run_diagnosis`` rebuild the
    corpus into a temporary directory and every forensic self-check passes.

Run from the repository root:

    .venv/bin/python -m pytest tests/test_forensic_63015.py -q
"""

import io
import json
import os
import sys
import tempfile
import unittest

import xlrd

HERE = os.path.dirname(os.path.abspath(__file__))
KIT_DIR = os.path.abspath(os.path.join(HERE, "..", "forensic_63015"))
sys.path.insert(0, KIT_DIR)
sys.path.insert(0, os.path.join(KIT_DIR, "kit"))

import biffkit  # noqa: E402
import build_samples  # noqa: E402
import diagnose  # noqa: E402

SAMPLES_DIR = os.path.join(KIT_DIR, "samples")
FIRST_NAME = build_samples.FIRST_NAME
SECOND_NAME = build_samples.SECOND_NAME
SHEET_NAME = build_samples.SHEET_NAME


def open_sheet(path, formatting_info=False, file_contents=None):
    book = xlrd.open_workbook(
        path, logfile=io.StringIO(), formatting_info=formatting_info,
        file_contents=file_contents)
    return book.sheet_by_index(0)


class TestForensic63015ShippedSamples(unittest.TestCase):

    def test_oracle_constants(self):
        self.assertEqual(len(FIRST_NAME), 8210)
        self.assertEqual(FIRST_NAME, "A" * 8208 + "甲乙")
        self.assertEqual(SECOND_NAME, "丙公司")

    def test_two_legal_volumes_same_visible_text(self):
        for key in ("legal_boundary_a", "legal_boundary_b_rt_ext"):
            with self.subTest(specimen=key):
                sheet = open_sheet(os.path.join(SAMPLES_DIR, key + ".xls"))
                self.assertEqual(sheet.name, SHEET_NAME)
                self.assertEqual(sheet.nrows, 2)
                self.assertEqual(sheet.cell_value(0, 0), FIRST_NAME)
                self.assertEqual(sheet.cell_value(1, 0), SECOND_NAME)

    def test_legal_b_carries_rich_runs_and_extension(self):
        sheet = open_sheet(
            os.path.join(SAMPLES_DIR, "legal_boundary_b_rt_ext.xls"),
            formatting_info=True)
        self.assertEqual(sheet.rich_text_runlist_map[(0, 0)],
                         [(1, 0), (0, 12)])

    def test_bad_seam_reproduces_truncation_and_bleed(self):
        sheet = open_sheet(os.path.join(SAMPLES_DIR, "bad_seam_bleed.xls"))
        self.assertEqual(sheet.cell_value(0, 0), "A" * 8208 + "丙公司")
        self.assertEqual(sheet.cell_value(1, 0), SECOND_NAME)

    def test_truncated_volume_is_corrupt_but_content_preserved(self):
        path = os.path.join(SAMPLES_DIR, "truncated_tail.xls")
        raw = open(path, "rb").read()

        with self.assertRaises(Exception):
            xlrd.open_workbook(path, logfile=io.StringIO())

        extracted = biffkit.extract_workbook_cfb(raw)
        records, truncation = biffkit.walk_records(extracted.stream)
        self.assertEqual(truncation["kind"], "short_record_header")
        self.assertEqual(truncation["available"], 1)
        self.assertEqual(truncation["trailing_bytes"], "0a")

        sst = next(r for r in records if r.code == biffkit.REC_SST)
        continues = [r.data for r in records if r.code == biffkit.REC_CONTINUE]
        strings, anomalies, _ = biffkit.decode_sst_table(
            sst.data, continues, expected_count=2)
        self.assertEqual([s.text for s in strings], [FIRST_NAME, SECOND_NAME])
        self.assertEqual(anomalies, [])

        labelsst = [r for r in records if r.code == biffkit.REC_LABELSST
                    and r.complete]
        self.assertEqual(len(labelsst), 2)

        repaired = raw + b"\x00" * 3
        sheet = open_sheet(path, file_contents=repaired)
        self.assertEqual(sheet.cell_value(0, 0), FIRST_NAME)
        self.assertEqual(sheet.cell_value(1, 0), SECOND_NAME)


class TestForensic63015ReplayPipeline(unittest.TestCase):

    def test_build_and_diagnose_in_temp_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            samples_dir = os.path.join(temp_dir, "samples")
            out_dir = os.path.join(temp_dir, "out")
            manifest = build_samples.build_all(samples_dir)
            self.assertEqual(set(manifest["samples"]), {
                "legal_boundary_a",
                "legal_boundary_b_rt_ext",
                "bad_seam_bleed",
                "truncated_tail",
            })
            for key in manifest["samples"]:
                self.assertTrue(os.path.getsize(
                    os.path.join(samples_dir, key + ".xls")) > 0)

            report = diagnose.run_diagnosis(samples_dir, out_dir)
            failed = [c for c in report["checks"] if not c["passed"]]
            self.assertEqual(failed, [], msg=json.dumps(
                failed, ensure_ascii=False, indent=2))

            bad = report["results"]["bad_seam_bleed"]
            self.assertEqual(
                bad["oracle_string_comparison"][0]["first_char_offset"], 8208)
            seam = bad["twin_diff"]["first_seam_record"]
            self.assertEqual(seam["record_name"], "CONTINUE")
            self.assertTrue(
                bad["twin_diff"]["bleed_source_proof"]["identical_byte_sequences"])

            trunc = report["results"]["truncated_tail"]
            self.assertFalse(trunc["xlrd_default"]["opened"])
            self.assertTrue(
                trunc["repair_replay"]["repair_replay_xlrd"]["A1_matches_oracle"])

            self.assertTrue(
                os.path.exists(os.path.join(out_dir, "diagnosis.json")))
            self.assertTrue(os.path.exists(os.path.join(out_dir,
                                                        "walk_bad_seam_bleed.txt")))


if __name__ == "__main__":
    unittest.main()
