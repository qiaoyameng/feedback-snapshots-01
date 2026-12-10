"""Acceptance-style tests for the GSB1109-PERSONAL-63048 stock-ref scenario.

Runs under both ``pytest`` and the repository's pinned ``.venv`` via
``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_DIR = REPO_ROOT / "scenario"
BUNDLE_PATH = SCENARIO_DIR / "bundle.json"
EVENT_PATH = SCENARIO_DIR / "events" / "withdraw-dup-ref-a.json"

sys.path.insert(0, str(REPO_ROOT))

from stockref import (  # noqa: E402
    build_report,
    load_bundle,
    load_event,
    recheck_after,
    extract_html,
)


def card_index(report):
    return {(card["repo"], card["card_id"]): card for card in report["cards"]}


class ScenarioBundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = load_bundle(BUNDLE_PATH)
        cls.t0 = build_report(cls.bundle, as_of="t0-duplicate")
        cls.t1 = build_report(cls.bundle, as_of="t1-withdrawn")
        cls.current = build_report(cls.bundle)
        cls.recheck = recheck_after(cls.bundle, load_event(EVENT_PATH),
                                    baseline_as_of="t0-duplicate")

    def test_bundle_shape_and_source_provenance(self):
        self.assertEqual({source["id"] for source in self.bundle["sources"]},
                         {"jia-page", "jia-frag-release", "yi-page"})
        self.assertEqual(len(self.bundle["cards"]), 8)
        reports = card_index(self.t1)
        for card_id in ("old-ledger-01", "prep-a", "prep-b", "cycle-card", "s4"):
            card = reports[("jia", card_id)]
            self.assertEqual(card["source"]["kind"], "page")
            self.assertEqual(card["source"]["id"], "jia-page")
            self.assertEqual(card["origin_label"], "整页")
        frag_card = reports[("jia", "frag-new-card")]
        self.assertEqual(frag_card["source"]["kind"], "fragment")
        self.assertEqual(frag_card["source"]["id"], "jia-frag-release")
        self.assertTrue(frag_card["origin_label"].startswith("片段"))

    def test_fostered_s4_still_belongs_to_jia_page(self):
        note = next(note for note in self.bundle["notes"]
                    if note["candidate_id"] == "jia-s4-in-table")
        location = note["location"]
        self.assertTrue(location["authored_in_table"])
        self.assertFalse(location["dom_in_table"])
        self.assertEqual(location["region"], "table-foster-outside")
        self.assertEqual(note["repo"], "jia")
        self.assertEqual(note["source_id"], "jia-page")
        self.assertEqual(note["origin_label"], "整页")
        jia_s4_card = card_index(self.t1)[("jia", "s4")]
        self.assertEqual(jia_s4_card["status"], "confirmed")
        self.assertEqual(jia_s4_card["stock"], 41)
        self.assertEqual(jia_s4_card["stock_source"]["candidate_id"], "jia-s4-in-table")

    def test_two_repos_have_distinct_s4(self):
        reports = card_index(self.t1)
        jia_s4 = reports[("jia", "s4")]
        yi_s4 = reports[("yi", "s4")]
        self.assertIsNot(jia_s4, yi_s4)
        self.assertEqual(jia_s4["stock"], 41)
        self.assertEqual(yi_s4["stock"], 77)
        self.assertEqual(jia_s4["stock_source"]["candidate_id"], "jia-s4-in-table")
        self.assertEqual(yi_s4["stock_source"]["candidate_id"], "yi-s4-own")
        self.assertIn("甲", jia_s4["resolved_text"])
        self.assertIn("乙", yi_s4["resolved_text"])

    def test_unreferenced_old_cards_use_card_face(self):
        reports = card_index(self.t1)
        old_jia = reports[("jia", "old-ledger-01")]
        old_yi = reports[("yi", "yi-plain-01")]
        for card, stock in ((old_jia, 7), (old_yi, 3)):
            self.assertEqual(card["status"], "confirmed")
            self.assertEqual(card["resolution"], "card_face")
            self.assertEqual(card["stock"], stock)
            self.assertEqual(card["stock_source"]["type"], "card_face")
            self.assertIsNone(card["data_stock_ref"])
            self.assertEqual(len(card["chain"]), 1)
            self.assertIn("卡面", card["card_text"])

    def test_cycle_returns_pending_reason_and_visible_chain(self):
        cycle_card = card_index(self.t1)[("jia", "cycle-card")]
        self.assertEqual(cycle_card["status"], "pending_review")
        self.assertIsNone(cycle_card["stock"])
        self.assertIsNone(cycle_card["stock_source"])
        pending = cycle_card["pending"]
        self.assertEqual(pending["code"], "cycle")
        self.assertEqual(pending["cycle_path"], ["cyc-a", "cyc-b", "cyc-a"])
        chain_ids = [hop.get("note_id") or hop.get("id") for hop in pending["visible_chain"]]
        self.assertEqual(chain_ids, ["cycle-card", "cyc-a", "cyc-b", "cyc-a"])
        self.assertIn("循环", pending["reason"])
        self.assertEqual(self.t1["summary"]["pending_reasons"], {"cycle": 1})

    def test_duplicate_official_candidates_pending_at_t0(self):
        reports = card_index(self.t0)
        for card_id in ("prep-a", "prep-b"):
            card = reports[("jia", card_id)]
            self.assertEqual(card["status"], "pending_review")
            self.assertIsNone(card["stock"])
            pending = card["pending"]
            self.assertEqual(pending["code"], "duplicate_official")
            self.assertEqual(pending["candidate_count"], 2)
            self.assertEqual({candidate["candidate_id"] for candidate in pending["candidates"]},
                             {"dup-ref-a", "dup-ref-b"})
            self.assertTrue(all(candidate["source_id"] == "jia-frag-release"
                                for candidate in pending["candidates"]))
            chain = pending["visible_chain"]
            ambiguous_hop = chain[-1]
            self.assertEqual(ambiguous_hop["note_id"], "dup-ref")
            self.assertEqual({c["candidate_id"] for c in ambiguous_hop["visible_candidates"]},
                             {"dup-ref-a", "dup-ref-b"})
        self.assertEqual(self.t0["summary"]["pending_reasons"],
                         {"duplicate_official": 2, "cycle": 1})
        self.assertEqual(self.t0["summary"]["confirmed"], 5)

    def test_withdrawal_restores_effective_reference(self):
        reports = card_index(self.t1)
        for card_id in ("prep-a", "prep-b"):
            card = reports[("jia", card_id)]
            self.assertEqual(card["status"], "confirmed")
            self.assertEqual(card["resolution"], "reference_chain")
            self.assertEqual(card["stock"], 26)
            self.assertEqual(card["stock_source"]["candidate_id"], "dup-ref-b")
            chain_candidates = [
                hop["selected_candidate"]["candidate_id"]
                for hop in card["chain"] if hop["kind"] == "note_ref"
            ]
            self.assertEqual(chain_candidates, ["dup-ref-b"])

    def test_only_confirmed_cards_carry_stock(self):
        for report in (self.t0, self.t1, self.current, self.recheck["current_report"]):
            for card in report["cards"]:
                if card["status"] != "confirmed":
                    self.assertIsNone(card["stock"], f"{card['card_id']} 待核卡不得带库存")
                    self.assertIsNone(card["stock_source"])
                    self.assertIsNotNone(card["pending"])
                else:
                    self.assertIn(card["resolution"], ("card_face", "reference_chain"))

    def test_incremental_scope_is_exactly_two_prepared_cards(self):
        scope = self.recheck["scope"]
        self.assertEqual(scope["affected_card_ids"], ["prep-a", "prep-b"])
        self.assertEqual(scope["affected_count"], 2)
        self.assertEqual(scope["recomputed_card_count"], 2)
        self.assertTrue(scope["recomputed_only_affected"])
        self.assertEqual(
            {(item["repo"], item["card_id"]) for item in scope["affected_card_keys"]},
            {("jia", "prep-a"), ("jia", "prep-b")},
        )
        rechecked = {(card["repo"], card["card_id"]): card for card in self.recheck["rechecked_cards"]}
        self.assertEqual(set(rechecked), {("jia", "prep-a"), ("jia", "prep-b")})
        for card in self.recheck["rechecked_cards"]:
            self.assertEqual(card["status"], "confirmed")
            self.assertEqual(card["stock"], 26)

        unchanged_keys = {(card["repo"], card["card_id"]) for card in self.recheck["unchanged_cards"]}
        self.assertIn(("yi", "s4"), unchanged_keys)
        self.assertIn(("yi", "yi-plain-01"), unchanged_keys)
        self.assertIn(("jia", "s4"), unchanged_keys)
        self.assertIn(("jia", "old-ledger-01"), unchanged_keys)
        self.assertIn(("jia", "cycle-card"), unchanged_keys)
        self.assertIn(("jia", "frag-new-card"), unchanged_keys)

        regions = {(group["repo"], group["source_id"]): group for group in self.recheck["regions"]}
        jia_page = regions[("jia", "jia-page")]
        self.assertEqual(jia_page["rechecked_card_ids"], ["prep-a", "prep-b"])
        self.assertEqual(set(jia_page["unchanged_card_ids"]),
                         {"old-ledger-01", "cycle-card", "s4"})
        frag_region = regions[("jia", "jia-frag-release")]
        self.assertEqual(frag_region["rechecked_card_ids"], [])
        self.assertEqual(frag_region["unchanged_card_ids"], ["frag-new-card"])
        yi_region = regions[("yi", "yi-page")]
        self.assertEqual(yi_region["rechecked_card_ids"], [])
        self.assertEqual(set(yi_region["unchanged_card_ids"]), {"s4", "yi-plain-01"})

        preserved = self.recheck["preserved_queryable"]
        self.assertEqual(preserved["other_repos"], ["yi"])
        preserved_region_keys = {(item["repo"], item["source_id"])
                                 for item in preserved["unchanged_regions"]}
        self.assertIn(("yi", "yi-page"), preserved_region_keys)
        self.assertIn(("jia", "jia-frag-release"), preserved_region_keys)

    def test_merged_current_matches_full_t1_report(self):
        merged = card_index(self.recheck["current_report"])
        t1 = card_index(self.t1)
        self.assertEqual(set(merged), set(t1))
        for key, expected in t1.items():
            actual = merged[key]
            self.assertEqual(actual["status"], expected["status"], key)
            self.assertEqual(actual["stock"], expected["stock"], key)
            expected_candidate = (expected["stock_source"] or {}).get("candidate_id")
            actual_candidate = (actual["stock_source"] or {}).get("candidate_id")
            self.assertEqual(actual_candidate, expected_candidate, key)

    def test_recheck_result_is_json_serializable(self):
        json.dumps(self.recheck, ensure_ascii=False)
        json.dumps(self.t0, ensure_ascii=False)
        json.dumps(self.t1, ensure_ascii=False)

    def test_unknown_as_of_raises(self):
        with self.assertRaises(ValueError):
            build_report(self.bundle, as_of="not-a-state")


class InlineContractTests(unittest.TestCase):
    def test_inline_html_bundle_with_cross_repo_same_id(self):
        jia_html = """
        <html><body>
          <section class="card" data-card-id="s4" data-stock-ref="s4">甲卡 s4 卡面</section>
          <div class="stock-note formal" data-note-id="s4" data-candidate-id="jia-1"
               data-status="official" data-stock="11">甲的 s4 说明库存 11</div>
        </body></html>
        """
        yi_html = """
        <html><body>
          <section class="card" data-card-id="s4" data-stock-ref="s4">乙卡 s4 卡面</section>
          <div class="stock-note formal" data-note-id="s4" data-candidate-id="yi-1"
               data-status="official" data-stock="22">乙的 s4 说明库存 22</div>
        </body></html>
        """
        bundle = {
            "repos": {"jia": {"label": "甲"}, "yi": {"label": "乙"}},
            "sources": [
                {"id": "jia-page", "repo": "jia", "kind": "page", "html": jia_html},
                {"id": "yi-page", "repo": "yi", "kind": "page", "html": yi_html},
            ],
        }
        report = build_report(bundle)
        index = card_index(report)
        self.assertEqual(index[("jia", "s4")]["stock"], 11)
        self.assertEqual(index[("yi", "s4")]["stock"], 22)

    def test_extract_html_fragment_chain(self):
        fragment = """
        <section class="card" data-card-id="c1" data-stock-ref="n1">卡</section>
        <div class="stock-note" data-note-id="n1" data-candidate-id="n1-1"
             data-stock-ref="n2">说明一</div>
        <div class="stock-note" data-note-id="n2" data-candidate-id="n2-1"
             data-stock="8">终端说明库存 8</div>
        """
        extracted = extract_html(fragment, repo="jia", kind="fragment", source_id="f1")
        self.assertEqual(len(extracted["cards"]), 1)
        self.assertEqual(len(extracted["notes"]), 2)
        bundle = {
            "repos": {"jia": {"label": "甲"}},
            "sources": [{"id": "f1", "repo": "jia", "kind": "fragment", "html": fragment}],
        }
        card = card_index(build_report(bundle))[("jia", "c1")]
        self.assertEqual(card["status"], "confirmed")
        self.assertEqual(card["stock"], 8)
        self.assertEqual([hop["note_id"] for hop in card["chain"] if hop["kind"] == "note_ref"],
                         ["n1", "n2"])
        self.assertEqual(card["origin_label"].startswith("片段"), True)


class CliTests(unittest.TestCase):
    def test_cli_report_and_root_shim(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            proc = subprocess.run(
                [sys.executable, "-m", "stockref", "report", str(BUNDLE_PATH),
                 "--as-of", "t1-withdrawn", "-o", str(out)],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["total_cards"], 8)

            proc_shim = subprocess.run(
                [sys.executable, str(REPO_ROOT / "stock_ref.py"), "report",
                 str(BUNDLE_PATH), "--compact"],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc_shim.returncode, 0, proc_shim.stderr)
            shim_report = json.loads(proc_shim.stdout)
            self.assertEqual(shim_report["summary"]["pending_review"], 1)

    def test_cli_recheck(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "recheck.json"
            proc = subprocess.run(
                [sys.executable, "-m", "stockref", "recheck", str(BUNDLE_PATH),
                 "--event", str(EVENT_PATH), "--baseline-as-of", "t0-duplicate",
                 "-o", str(out)],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(result["scope"]["affected_card_ids"], ["prep-a", "prep-b"])


class Html5libBaselineTests(unittest.TestCase):
    def test_seeded_html5lib_fragment_baseline(self):
        import html5lib
        document = html5lib.parseFragment("<p>fixture</p>")
        self.assertEqual(document[0].text, "fixture")


if __name__ == "__main__":
    unittest.main(verbosity=2)
