"""Tests for the errata reconciliation tool.

The fixtures are committed under ``tests/samples/errata``.  They were produced
by ``examples/errata/build_fixtures.py`` and are fully static here, so the
suite runs without ``xlwt``.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from errata_recon import (
    Approval,
    Journal,
    Layout,
    MovementPermit,
    ReconError,
    Reconciler,
    build_origin_index,
    money,
    parse_errata_text,
    read_approvals,
    read_errata,
    read_pages,
    read_permits,
)
from errata_recon.util import sign_permit

from .helpers import from_sample

SAMPLE_DIR = from_sample("errata")
SECRET = open(os.path.join(SAMPLE_DIR, "permit_secret.txt"), encoding="utf-8").read().strip()


def load_fixture():
    pages = read_pages(os.path.join(SAMPLE_DIR, "ledger_main.xls"), page_id="MAIN")
    pages += read_pages(os.path.join(SAMPLE_DIR, "ledger_alt.xls"), page_id="ALT")
    errata = read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))
    permits = read_permits(os.path.join(SAMPLE_DIR, "permits.json"))
    approvals = read_approvals(os.path.join(SAMPLE_DIR, "approvals.json"))
    origins = build_origin_index(pages, original_path=os.path.join(SAMPLE_DIR, "origins.json"))
    return pages, errata, permits, approvals, origins


def build_reconciler(journal=None):
    pages, errata, permits, approvals, origins = load_fixture()
    reconciler = Reconciler(
        pages,
        errata,
        permits,
        approvals,
        origins,
        permit_secret=SECRET,
        journal=journal,
    )
    reconciler.resolve()
    return reconciler


class CoordinateTests(unittest.TestCase):
    def test_sheet_rows_keep_true_a1_addresses(self):
        pages, _, _, _, _ = load_fixture()
        main = pages[0]
        self.assertEqual(main.page_id, "MAIN")
        self.assertEqual(main.rows[0].txn, "T-001")
        self.assertEqual(main.rows[0].amount_cell, "D2")

    def test_d10_belongs_to_inserted_transaction(self):
        pages, _, _, _, _ = load_fixture()
        main = pages[0]
        self.assertEqual(main.row_at_cell("D10").txn, "T-900")
        self.assertEqual(main.row_at_cell("D11").txn, "T-100")
        self.assertEqual(main.row_at_cell("D11").amount, money("120.00"))

    def test_same_named_page_carries_duplicate_candidate(self):
        pages, _, _, _, _ = load_fixture()
        alt = pages[1]
        self.assertEqual(alt.sheet, "JOURNAL")
        self.assertEqual(alt.rows[1].txn, "T-100")
        self.assertEqual(alt.rows[1].amount, money("120.00"))
        self.assertEqual(alt.rows[1].document, "DOC-100A")


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.reconciler = build_reconciler()

    def test_signed_move_permit_updates_d11(self):
        resolution = self.reconciler.resolutions["ERR-100"]
        self.assertEqual(resolution.status, "adopted_moved")
        self.assertTrue(resolution.adopted)
        self.assertEqual(resolution.current.cell, "D11")
        self.assertIn("PM-100", resolution.reason)
        self.assertEqual(resolution.current.amount, money("120.00"))

    def test_unsigned_or_unrelated_move_is_not_adopted(self):
        resolution = self.reconciler.resolutions["ERR-500"]
        self.assertEqual(resolution.status, "rejected_unpermitted_move")
        self.assertFalse(resolution.adopted)
        self.assertEqual(resolution.current.cell, "D13")

    def test_permit_signature_is_verified(self):
        permit = MovementPermit(
            permit_id="PM-FAKE",
            from_cell="D10",
            to_cell="D11",
            txn="T-100",
            amount=money("120.00"),
            signature="deadbeef",
        )
        self.assertFalse(permit.verify(SECRET))
        sign_permit(permit, SECRET)
        self.assertTrue(permit.verify(SECRET))

    def test_missing_page_keeps_actual_candidate(self):
        resolution = self.reconciler.resolutions["ERR-400"]
        self.assertEqual(resolution.status, "rejected_page_missing")
        self.assertFalse(resolution.adopted)
        self.assertTrue(resolution.candidates)
        self.assertEqual(resolution.candidates[0].txn, "T-500")
        self.assertEqual(resolution.candidates[0].cell, "D19")

    def test_same_page_same_old_value_is_a_candidate(self):
        resolution = self.reconciler.resolutions["ERR-102"]
        self.assertEqual(resolution.status, "rejected_duplicate_target")
        self.assertFalse(resolution.adopted)
        self.assertEqual(resolution.current.cell, "D11")

    def test_move_without_a_signed_permit_is_rejected_on_any_page(self):
        text = (
            "ERR-A | page=MAIN | sheet=JOURNAL | cell=D10 | txn=T-100 | "
            "old=120.00 | new=150.00 | debit"
        )
        pages, _, _, _, origins = load_fixture()
        entry = parse_errata_text(text)[0]
        reconciler = Reconciler(pages, [entry], [], [], origins)
        reconciler.resolve()
        resolution = reconciler.resolutions["ERR-A"]
        self.assertEqual(resolution.status, "rejected_unpermitted_move")
        self.assertEqual(resolution.current.cell, "D11")
        self.assertFalse(resolution.adopted)
    def test_old_value_mismatch_rejects_the_entry(self):
        resolution = self.reconciler.resolutions["ERR-301"]
        self.assertEqual(resolution.status, "rejected_old_mismatch")
        self.assertEqual(resolution.current.cell, "D18")
        self.assertEqual(resolution.current.amount, money("405.00"))
        self.assertEqual(resolution.entry.old, money("400.00"))


class LookalikeCandidateTests(unittest.TestCase):
    def test_other_page_lookalike_is_reported_but_not_adopted(self):
        reconciler = build_reconciler()
        resolution = reconciler.resolutions["ERR-100"]
        self.assertEqual(resolution.current.page_id, "MAIN")
        lookalikes = [
            candidate for candidate in resolution.candidates
            if candidate.source == "same_name_page_candidate"
        ]
        self.assertEqual(len(lookalikes), 1)
        self.assertEqual(lookalikes[0].page_id, "ALT")
        self.assertEqual(lookalikes[0].amount, money("120.00"))

    def test_same_named_page_without_a_permit_stays_ambiguous(self):
        pages, errata, permits, approvals, origins = load_fixture()
        errata_text = "ERR-X | page=JOURNAL | sheet=JOURNAL | cell=D10 | txn=T-100 | old=120.00 | new=150.00 | debit"
        entry = parse_errata_text(errata_text)[0]
        reconciler = Reconciler(pages, [entry], [], [], origins)
        reconciler.resolve()
        resolution = reconciler.resolutions["ERR-X"]
        self.assertIn(resolution.status, {"rejected_ambiguous", "rejected_unpermitted_move"})
        self.assertFalse(resolution.adopted)


class PairTests(unittest.TestCase):
    def setUp(self):
        self.reconciler = build_reconciler()

    def test_ready_pair_posts_both_sides(self):
        decision = self.reconciler.pair_decisions["P-100"]
        self.assertEqual(decision.status, "ready")
        self.assertTrue(decision.can_post)
        posting = [p for p in self.reconciler.postings if p.ticket_id == "P-100"][0]
        self.assertEqual([entry.entry.errata_id for entry in posting.entries], ["ERR-100"])

    def test_old_mismatch_rejects_the_whole_pair(self):
        decision = self.reconciler.pair_decisions["P-300"]
        self.assertEqual(decision.status, "rejected")
        self.assertFalse(decision.can_post)
        for entry in ("ERR-300", "ERR-301"):
            resolution = self.reconciler.resolutions[entry]
            self.assertFalse(resolution.adopted)
        self.assertFalse(
            any(posting.ticket_id == "P-300" for posting in self.reconciler.postings)
        )

    def test_one_prior_processing_keeps_only_the_remaining_side(self):
        decision = self.reconciler.pair_decisions["P-200"]
        self.assertEqual(decision.status, "resumable_after_prior_side")
        self.assertTrue(decision.can_post)
        posting = [p for p in self.reconciler.postings if p.ticket_id == "P-200"][0]
        self.assertEqual(
            [entry.entry.errata_id for entry in posting.entries], ["ERR-201", "ERR-200"]
        )
        debit = self.reconciler.resolutions["ERR-200"]
        self.assertEqual(debit.status, "already_processed")
        self.assertIn("300.00", debit.reason)
        self.assertIn("310.00", debit.reason)
        self.assertEqual(debit.current.cell, "D15")

    def test_pair_with_a_missing_side_is_rejected(self):
        decision = self.reconciler.pair_decisions["P-400"]
        self.assertEqual(decision.status, "rejected")
        self.assertFalse(decision.can_post)

    def test_missing_page_candidate_does_not_post(self):
        self.assertEqual(self.reconciler.resolutions["ERR-400"].status, "rejected_page_missing")
        self.assertEqual(self.reconciler.resolutions["ERR-400"].candidates[0].cell, "D19")

    def test_duplicate_permit_scope_prevents_double_posting(self):
        decision = self.reconciler.pair_decisions["P-102"]
        self.assertEqual(decision.status, "rejected")
        posting_ids = [e.entry.errata_id for p in self.reconciler.postings for e in p.entries]
        self.assertEqual(posting_ids.count("ERR-102"), 0)
        self.assertEqual(posting_ids.count("ERR-100"), 1)


class ApprovalTests(unittest.TestCase):
    def test_acceptance_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "journal.jsonl")
            journal = Journal(path)
            approval = Approval(
                approval_id="A-1",
                approval_key="A-1",
                ticket_id="TICK-1",
                side="debit",
                amount=money("100.00"),
                document="DOC-1",
            )
            self.assertTrue(journal.accept(approval))
            self.assertFalse(journal.accept(approval))
            events = [json.loads(line) for line in open(path, encoding="utf-8")]
            self.assertEqual([e["event"] for e in events], ["accepted"])

    def test_same_amount_on_another_document_is_retained(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "journal.jsonl")
            journal = Journal(path)
            first = Approval(
                approval_id="A-1",
                approval_key="A-1",
                ticket_id="TICK-1",
                side="debit",
                amount=money("100.00"),
                document="DOC-1",
            )
            second = Approval(
                approval_id="A-1",
                approval_key="A-1",
                ticket_id="TICK-1",
                side="debit",
                amount=money("100.00"),
                document="DOC-2",
            )
            self.assertTrue(journal.accept(first))
            self.assertTrue(journal.accept(second))
            self.assertEqual(len(journal.acceptances), 2)

    def test_issue_requires_an_accepted_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            result = journal.issue("TICK-9", "A-9", amount="100.00")
            self.assertEqual(result["status"], "rejected_unaccepted")

    def test_issue_then_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            journal.accept_entry(
                read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))[0]
            )
            entry = read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))[0]
            journal.accept_entry(entry)
            issued = journal.issue(entry.ticket_id, entry.approval_id, amount=entry.old)
            self.assertEqual(issued["status"], "issued")
            reopened = journal.reopen(entry.ticket_id, entry.approval_id)
            self.assertEqual(reopened["status"], "reopened")

    def test_cannot_reopen_something_never_issued(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            reopened = journal.reopen("TICK-404", "A-404")
            self.assertEqual(reopened["status"], "rejected_not_issued")

    def test_reopen_and_reissue_creates_a_new_version(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            entry = read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))[0]
            journal.accept_entry(entry)
            first = journal.issue(entry.ticket_id, entry.approval_id, amount=entry.old)
            self.assertEqual(first["product"]["version"], 1)
            result = journal.reopen_and_reissue(
                entry.ticket_id, entry.approval_id, amount=entry.old
            )
            self.assertEqual(result["status"], "reissued_new_version")
            self.assertEqual(result["version"], 2)
            self.assertEqual(len(journal.acceptances), 1)

    def test_reissue_keeps_one_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            entry = read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))[0]
            journal.accept_entry(entry)
            journal.issue(entry.ticket_id, entry.approval_id, amount=entry.old)
            result = journal.reissue(entry.ticket_id, entry.approval_id)
            self.assertEqual(result["status"], "reissued")
            self.assertEqual(result["acceptance_count"], 1)

    def test_repeated_issue_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            entry = read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))[0]
            journal.accept_entry(entry)
            first = journal.issue(entry.ticket_id, entry.approval_id, amount=entry.old)
            second = journal.issue(entry.ticket_id, entry.approval_id, amount=entry.old)
            self.assertEqual(first["status"], "issued")
            self.assertEqual(second["status"], "already_issued")
            self.assertEqual(len(journal.products), 1)


class OriginTests(unittest.TestCase):
    def setUp(self):
        self.reconciler = build_reconciler()

    def test_moved_original_points_at_current_cell(self):
        origin = self.reconciler.resolutions["ERR-100"].original
        self.assertIsNotNone(origin)
        self.assertEqual(origin.original_cell, "D10")
        self.assertEqual(origin.current_cell, "D11")
        self.assertEqual(origin.status, "moved")

    def test_original_still_links_to_its_real_current_row(self):
        origin = self.reconciler.resolutions["ERR-201"].original
        self.assertIsNotNone(origin)
        self.assertEqual(origin.original_cell, "D21")
        self.assertEqual(origin.current_cell, "D16")
        self.assertEqual(origin.status, "moved")

    def test_ordinary_uncorrected_cell_is_lookupable(self):
        pages, errata, permits, approvals, origins = load_fixture()
        lookup = {origin.original_cell: origin for origin in origins}
        self.assertIn("D2", lookup)
        self.assertEqual(lookup["D2"].status, "unchanged")
        self.assertEqual(lookup["D2"].current_cell, "D2")
        self.assertNotIn("D2", {entry.cell for entry in errata})


class EvidenceTests(unittest.TestCase):
    def test_amount_finds_posting_and_permit(self):
        reconciler = build_reconciler()
        evidence = reconciler.evidence_for_amount("120.00")
        self.assertIn("D11", [row["cell"] for row in evidence["rows"]])
        self.assertTrue(any(p["permit_id"] == "PM-100" for p in evidence["permits"]))
        self.assertTrue(evidence["origins"])

    def test_amount_finds_journal_product(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            entry = read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))[0]
            journal.accept_entry(entry)
            journal.issue(entry.ticket_id, entry.approval_id, amount=entry.old)
            reconciler = build_reconciler(journal=journal)
            evidence = reconciler.evidence_for_amount("120.00")
            self.assertTrue(evidence["postings"])
            posting = evidence["postings"][0]
            self.assertEqual(posting["ticket_id"], entry.ticket_id)
            self.assertEqual(posting["approval_key"], entry.approval_id)
            self.assertTrue(posting["acceptance"])


class VersionTests(unittest.TestCase):
    """The version writer must skip rejected pairs and keep other cells."""

    def test_correction_set_excludes_a_rejected_pair(self):
        from errata_recon.version import _row_corrections

        reconciler = build_reconciler()
        corrections, applied = _row_corrections(reconciler)
        applied_ids = {item["errata_id"] for item in applied}
        self.assertIn("ERR-100", applied_ids)
        self.assertIn("ERR-201", applied_ids)
        self.assertNotIn("ERR-300", applied_ids)
        self.assertNotIn("ERR-301", applied_ids)
        self.assertNotIn("ERR-400", applied_ids)
        self.assertNotIn(("MAIN", "D17"), corrections)
        self.assertNotIn(("MAIN", "D18"), corrections)

    def test_rejected_pair_leaves_both_cells_unchanged(self):
        try:
            import xlwt  # noqa: F401
        except ImportError:
            self.skipTest("xlwt not installed; the writer is optional")
        from errata_recon.version import apply_corrections

        reconciler = build_reconciler()
        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, "corrected.xls")
            manifest = apply_corrections(
                reconciler,
                os.path.join(SAMPLE_DIR, "ledger_main.xls"),
                output,
            )
            import xlrd

            book = xlrd.open_workbook(output)
            sheet = book.sheet_by_name("JOURNAL")
            # P-300 is rejected because ERR-301 fails its old value.
            self.assertEqual(sheet.cell_value(16, 3), 400.0)  # D17
            self.assertEqual(sheet.cell_value(17, 3), 405.0)  # D18
            self.assertEqual(sheet.cell_value(10, 3), 150.0)  # D11 corrected
            self.assertEqual(sheet.cell_value(10, 2), "T-100")
            self.assertEqual(sheet.cell_value(1, 3), 100.0)  # D2 untouched
            applied = {item["errata_id"] for item in manifest["applied"]}
            self.assertIn("ERR-100", applied)
            self.assertNotIn("ERR-301", applied)
            self.assertNotIn("ERR-300", applied)


class SameAmountDifferentDocumentTests(unittest.TestCase):
    def test_same_amount_against_another_document_is_kept(self):
        text = """
ERR-S1 | page=MAIN | cell=D17 | txn=T-300 | old=400.00 | new=450.00 | debit | P-S1 | DOC-300 | A-S1 | TICK-S1
ERR-S2 | page=MAIN | cell=D19 | txn=T-500 | old=500.00 | new=500.00 | debit | P-S2 | DOC-500 | A-S2 | TICK-S2
"""
        pages, _, _, _, origins = load_fixture()
        entries = parse_errata_text(text)
        reconciler = Reconciler(pages, entries, [], [], origins)
        reconciler.resolve()
        self.assertTrue(reconciler.resolutions["ERR-S1"].adopted)
        self.assertTrue(reconciler.resolutions["ERR-S2"].adopted)
        posting_ids = [e.entry.errata_id for p in reconciler.postings for e in p.entries]
        self.assertEqual(posting_ids.count("ERR-S1"), 1)
        self.assertEqual(posting_ids.count("ERR-S2"), 1)


class EvidenceByDocumentTests(unittest.TestCase):
    def test_original_document_finds_row_and_origin(self):
        reconciler = build_reconciler()
        evidence = reconciler.evidence_for_document("DOC-100")
        self.assertTrue(evidence["rows"])
        self.assertEqual(evidence["rows"][0]["cell"], "D11")
        self.assertTrue(evidence["origins"])
        self.assertEqual(evidence["origins"][0]["original_cell"], "D10")

    def test_ordinary_document_finds_unchanged_cell(self):
        reconciler = build_reconciler()
        evidence = reconciler.evidence_for_document("DOC-001")
        self.assertEqual(evidence["rows"][0]["cell"], "D2")
        self.assertEqual(evidence["origins"][0]["status"], "unchanged")


class OneApprovalTests(unittest.TestCase):
    def test_one_approval_covers_both_pair_sides_once(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(os.path.join(directory, "journal.jsonl"))
            entries = [
                entry for entry in read_errata(os.path.join(SAMPLE_DIR, "errata.txt"))
                if entry.pair_id == "P-100"
            ]
            for entry in entries:
                journal.accept_entry(entry)
            self.assertEqual(len(journal.acceptances), 1)
            self.assertEqual(
                [(a.approval_key, a.ticket_id) for a in journal.acceptances],
                [("A-100", "TICK-100")],
            )


class ParserTests(unittest.TestCase):
    def test_key_value_errata_line(self):
        entries = parse_errata_text(
            "E-9 | page=MAIN | sheet=JOURNAL | cell=D10 | txn=T-9 | old=5 | new=7 | side=debit"
        )
        self.assertEqual(entries[0].cell, "D10")
        self.assertEqual(entries[0].old, money("5.00"))
        self.assertEqual(entries[0].side, "debit")

    def test_header_and_rows(self):
        text = "[errata_id, page, cell, txn, old, new]\nERR-1, MAIN, D10, T-1, 5, 7\n"
        entries = parse_errata_text(text)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].errata_id, "ERR-1")
        self.assertEqual(entries[0].cell, "D10")

    def test_side_aliases(self):
        entries = parse_errata_text("cell=D10 | side=借 | old=1")
        self.assertEqual(entries[0].side, "debit")
        entries = parse_errata_text("cell=D10 | side=贷 | old=1")
        self.assertEqual(entries[0].side, "credit")

    def test_bad_cell_is_rejected(self):
        with self.assertRaises(ReconError):
            parse_errata_text("cell=ZZ0 | old=1")


class LayoutTests(unittest.TestCase):
    def test_custom_layout(self):
        layout = Layout.from_spec("txn=C,amount=G,side=H,date=A,description=B,doc=I")
        self.assertEqual(layout.amount, "G")
        self.assertEqual(layout.document, "I")
