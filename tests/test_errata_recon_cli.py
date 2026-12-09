"""CLI smoke tests for the errata reconciliation tool."""

from __future__ import annotations

import json
import os
import unittest

from errata_recon.cli import main
from errata_recon.readers import read_errata

from .helpers import from_sample

SAMPLE_DIR = from_sample("errata")


def _base_args():
    return [
        "--page-map",
        "MAIN=%s" % os.path.join(SAMPLE_DIR, "ledger_main.xls"),
        "--page-map",
        "ALT=%s" % os.path.join(SAMPLE_DIR, "ledger_alt.xls"),
        "--errata",
        os.path.join(SAMPLE_DIR, "errata.txt"),
        "--permits",
        os.path.join(SAMPLE_DIR, "permits.json"),
        "--approvals",
        os.path.join(SAMPLE_DIR, "approvals.json"),
        "--origins",
        os.path.join(SAMPLE_DIR, "origins.json"),
        "--permit-secret-file",
        os.path.join(SAMPLE_DIR, "permit_secret.txt"),
    ]


class CliTests(unittest.TestCase):
    def test_report_returns_resolutions(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, "report.json")
            code = main(["report", "--summary", "--out", output] + _base_args())
            self.assertEqual(code, 0)
            payload = json.load(open(output, encoding="utf-8"))
            statuses = {entry["errata_id"]: entry["status"] for entry in payload["entries"]}
            self.assertEqual(statuses["ERR-100"], "adopted_moved")
            self.assertEqual(statuses["ERR-301"], "rejected_old_mismatch")

    def test_resolve_single_entry(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, "one.json")
            code = main(["resolve", "--errata-id", "ERR-400", "--out", output] + _base_args())
            self.assertEqual(code, 0)
            payload = json.load(open(output, encoding="utf-8"))
            self.assertEqual(payload["status"], "rejected_page_missing")
            self.assertEqual(payload["candidates"][0]["cell"], "D19")

    def test_accept_is_recorded_once(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "journal.jsonl")
            first = main(
                [
                    "accept",
                    "--journal",
                    journal,
                    "--ticket",
                    "TICK-100",
                    "--approval",
                    "A-100",
                    "--side",
                    "debit",
                    "--document",
                    "DOC-100",
                    "--amount",
                    "120.00",
                ]
            )
            second = main(
                [
                    "accept",
                    "--journal",
                    journal,
                    "--ticket",
                    "TICK-100",
                    "--approval",
                    "A-100",
                    "--side",
                    "debit",
                    "--document",
                    "DOC-100",
                    "--amount",
                    "120.00",
                ]
            )
            self.assertEqual(first, 0)
            self.assertEqual(second, 0)
            events = [json.loads(line) for line in open(journal, encoding="utf-8")]
            self.assertEqual([event["event"] for event in events], ["accepted"])

    def test_issue_reopen_reissue_cycle(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "journal.jsonl")
            args = [
                "--journal",
                journal,
                "--ticket",
                "TICK-100",
                "--approval",
                "A-100",
            ]
            self.assertEqual(
                main(
                    [
                        "accept",
                    ]
                    + args
                    + ["--side", "debit", "--document", "DOC-100", "--amount", "120.00"]
                ),
                0,
            )
            self.assertEqual(main(["issue"] + args), 0)
            self.assertEqual(main(["reopen"] + args), 0)
            self.assertEqual(main(["reissue"] + args), 0)
            events = [json.loads(line) for line in open(journal, encoding="utf-8")]
            self.assertEqual(
                [event["event"] for event in events],
                ["accepted", "issued", "reopened", "reissued"],
            )
            self.assertEqual(len([e for e in events if e["event"] == "accepted"]), 1)

    def test_accept_entry_from_txt(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "journal.jsonl")
            code = main(
                [
                    "accept-entry",
                    "--journal",
                    journal,
                    "--errata",
                    os.path.join(SAMPLE_DIR, "errata.txt"),
                    "--errata-id",
                    "ERR-100",
                ]
            )
            self.assertEqual(code, 0)
            events = [json.loads(line) for line in open(journal, encoding="utf-8")]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["approval_key"], "A-100")

    def test_reopen_rejects_never_issued(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "journal.jsonl")
            code = main(
                [
                    "reopen",
                    "--journal",
                    journal,
                    "--ticket",
                    "TICK-404",
                    "--approval",
                    "A-404",
                ]
            )
            self.assertEqual(code, 1)
