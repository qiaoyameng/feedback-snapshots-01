"""Acceptance checks for the GSB1109-PERSONAL-62813 offline replay."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPLAY_DIR = Path(__file__).resolve().parents[1]
if str(REPLAY_DIR) not in sys.path:
    sys.path.insert(0, str(REPLAY_DIR))

import build_fixtures  # noqa: E402
from region_replay.replay import A2_LAST_URL, V1_INDEX_URL, V2_INDEX_URL, main, run_replay  # noqa: E402
from region_replay.transport import OfflineTransport  # noqa: E402
from region_replay.parsing import parse_index  # noqa: E402

FIXTURES_DIR = REPLAY_DIR / "fixtures"
LEDGER_PATH = FIXTURES_DIR / "state" / "ledger.json"


@pytest.fixture
def replay_result(tmp_path):
    return run_replay(
        fixtures_dir=FIXTURES_DIR,
        ledger_path=LEDGER_PATH,
        output_dir=tmp_path / "out",
    )


def test_frozen_fixtures_match_builder(tmp_path):
    generated = tmp_path / "fixtures"
    build_fixtures.generate(generated)
    committed = {path.relative_to(FIXTURES_DIR): path for path in FIXTURES_DIR.rglob("*") if path.is_file()}
    regenerated = {path.relative_to(generated): path for path in generated.rglob("*") if path.is_file()}
    assert set(committed) == set(regenerated)
    for relative, committed_path in committed.items():
        assert committed_path.read_bytes() == regenerated[relative].read_bytes(), relative


def test_parsel_reads_index_positions_and_declared_ranges():
    transport = OfflineTransport(FIXTURES_DIR / "site")
    old_index = parse_index(transport.fetch(V1_INDEX_URL).html, V1_INDEX_URL, "v1")
    new_index = parse_index(transport.fetch(V2_INDEX_URL).html, V2_INDEX_URL, "v2")

    assert [(r.position, r.region) for r in old_index.regions] == [(0, "A"), (1, "B")]
    assert [(r.position, r.region) for r in new_index.regions] == [(0, "A1"), (1, "A2"), (2, "B")]
    old_a = old_index.regions[0]
    assert (old_a.range_start, old_a.range_end, old_a.pages, old_a.page_size) == (
        "A-0001",
        "A-0120",
        2,
        60,
    )
    a1, a2, b = new_index.regions
    assert (a1.range_start, a1.range_end) == ("A-0001", "A-0060")
    assert (a2.range_start, a2.range_end, a2.pages) == ("A-0061", "A-0120", 3)
    assert (b.range_start, b.range_end) == ("B-0001", "B-0048")
    assert old_index.regions[1].href != b.href
    assert "catalog-old.gsb62813.test" in old_index.regions[1].href


def test_lineage_is_exact_split_plus_address_move(replay_result):
    lineage = replay_result["lineage"]
    assert len(lineage["splits"]) == 1
    split = lineage["splits"][0]
    assert split["old_region"] == "A"
    assert split["partition_exact"] is True
    assert split["disjoint"] is True
    assert [child["region"] for child in split["children"]] == ["A1", "A2"]
    assert len(lineage["moves"]) == 1
    move = lineage["moves"][0]
    assert (move["old_region"], move["new_region"]) == ("B", "B")
    assert move["url_changed"] is True
    assert replay_result["content_equivalence"]["A_split"]["identical"] is True
    assert replay_result["content_equivalence"]["B_move"]["identical"] is True


def test_correct_plan_dispatches_exactly_a2_last_page(replay_result):
    tasks = replay_result["redispatched_tasks"]
    assert [task["task_id"] for task in tasks] == ["T-v2-A2-p3"]
    task = tasks[0]
    assert task["region"] == "A2"
    assert (task["page"], task["total_pages"]) == (3, 3)
    assert task["expected_range"] == "A-0101..A-0120"
    assert len(task["expected_ids"]) == 20
    assert task["url"] == A2_LAST_URL

    statuses = {
        (decision["catalog"], decision["region"], decision["page"]): decision["status"]
        for decision in replay_result["plan_before_late"]["decisions"]
    }
    assert statuses[("v2", "A1", 1)] == "covered_reconciled_split"
    assert statuses[("v2", "A1", 2)] == "covered_reconciled_split"
    assert statuses[("v2", "A2", 1)] == "covered_receipt"
    assert statuses[("v2", "A2", 2)] == "covered_receipt"
    assert statuses[("v2", "A2", 3)] == "dispatch"
    assert statuses[("v2", "B", 1)] == "covered_alias_move"
    assert statuses[("v2", "B", 2)] == "covered_alias_move"


def test_missing_snapshot_lists_only_a2_tail_on_both_books(replay_result):
    before = replay_result["missing_before_late"]
    assert [task["expected_range"] for task in before["new_catalog"]] == ["A-0101..A-0120"]
    old_gaps = {view["region"]: view for view in before["old_catalog"]}
    assert set(old_gaps) == {"A"}
    old_a_p2 = old_gaps["A"]
    assert old_a_p2["page"] == 2
    assert old_a_p2["missing_range"] == "A-0101..A-0120"
    held_accounts = {coverage["account"] for coverage in old_a_p2["cross_coverage"]}
    assert "v2/A2#p1" in held_accounts
    assert "v2/A2#p2" in held_accounts


def test_late_response_gets_reasonable_dual_ledger_attribution(replay_result):
    late = replay_result["late_response"]
    assert late["page_region"] == "A2"
    assert late["page_page"] == 3
    assert late["page_total"] == 3
    assert late["record_ids"] == [f"A-{number:04d}" for number in range(101, 121)]
    assert late["sha_verified"] is True
    assert late["ingested_records"] == 20
    assert late["receipt_id"] == "rcpt-v2-A2-p3-late"
    assert replay_result["idempotency"] == {
        "second_ingest_created_records": 0,
        "duplicate_receipt_skipped": True,
    }

    assert len(replay_result["attribution"]) == 2
    new_binding, old_binding = replay_result["attribution"]
    assert new_binding["account"] == "v2/A2#p3"
    assert new_binding["within_declared_range"] is True
    assert new_binding["reasonable"] is True
    assert old_binding["account"] == "v1/A#p2"
    assert old_binding["within_declared_range"] is True
    assert old_binding["reasonable"] is True
    assert old_binding["batch_range"] == "A-0101..A-0120"
    assert old_binding["old_page_missing_after"] == []
    coverage_accounts = {item["account"] for item in old_binding["old_page_coverage_after"]}
    assert "v2/A2#p3" in coverage_accounts

    assert replay_result["plan_after_late"]["tasks"] == []
    assert all(not view["missing_ids"] for view in replay_result["old_account_after"])

    invariants = {item["name"]: item["passed"] for item in replay_result["invariants"]}
    assert all(invariants.values())


def test_naive_plans_show_the_two_traps(replay_result):
    position_tasks = [task["task_id"] for task in replay_result["naive_plans"]["position"]["tasks"]]
    assert position_tasks == ["NAIVE-POS-B-p1", "NAIVE-POS-B-p2"]
    assert not any("A2" in task_id for task_id in position_tasks)

    url_tasks = [task["task_id"] for task in replay_result["naive_plans"]["url"]["tasks"]]
    assert url_tasks == [
        "NAIVE-URL-A1-p1",
        "NAIVE-URL-A1-p2",
        "NAIVE-URL-A2-p3",
        "NAIVE-URL-B-p1",
        "NAIVE-URL-B-p2",
    ]


def test_replay_writes_artifacts_and_keeps_checkpoint_ledger_untouched(tmp_path):
    out_dir = tmp_path / "artifacts"
    result = run_replay(
        fixtures_dir=FIXTURES_DIR,
        ledger_path=LEDGER_PATH,
        output_dir=out_dir,
    )
    assert (out_dir / "replay-result.json").is_file()
    assert (out_dir / "replay-report.md").is_file()
    assert (out_dir / "replay-events.jsonl").is_file()
    assert (out_dir / "ledger-after-late.json").is_file()
    events = [json.loads(line) for line in (out_dir / "replay-events.jsonl").read_text().splitlines()]
    phases = {(event["phase"], event["event"]) for event in events}
    assert ("dispatch", "task_dispatched_but_response_held_late") in phases
    assert ("late_arrival", "last_page_response_arrived_late") in phases

    checkpoint = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    assert all(receipt["receipt_id"] != "rcpt-v2-A2-p3-late" for receipt in checkpoint["receipts"])
    assert "A-0101" not in checkpoint["warehouse"]
    assert "A-0120" not in checkpoint["warehouse"]

    after = json.loads((out_dir / "ledger-after-late.json").read_text(encoding="utf-8"))
    assert "A-0101" in after["warehouse"] and "A-0120" in after["warehouse"]
    assert any(receipt["receipt_id"] == "rcpt-v2-A2-p3-late" for receipt in after["receipts"])
    assert len(result["events"]) == len(events)


def test_replay_is_deterministic(tmp_path):
    first = run_replay(FIXTURES_DIR, LEDGER_PATH, tmp_path / "a")
    second = run_replay(FIXTURES_DIR, LEDGER_PATH, tmp_path / "b")
    assert json.dumps(first, ensure_ascii=False, sort_keys=True) == json.dumps(
        second, ensure_ascii=False, sort_keys=True
    )


def test_cli_main_writes_report(tmp_path, capsys):
    exit_code = main(["--out", str(tmp_path / "cli-out")])
    assert exit_code == 0
    assert (tmp_path / "cli-out" / "replay-report.md").is_file()
    captured = capsys.readouterr()
    assert "T-v2-A2-p3" in captured.out
