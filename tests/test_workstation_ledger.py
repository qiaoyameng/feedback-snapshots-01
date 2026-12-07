"""GSB1109-PERSONAL-62850 老工位清单增量台账的回归测试。

覆盖任务的全部硬约束：
- sqlite-utils 保持普通导入并以 Database 落库；
- 三批倒序资料且只有一个分区的一列被显式清空；
- 按批号/实际列/覆盖分区采用，半份全量不碰另一分区；
- 只有可证齐全全量才能把缺失列解释为缺省；显式清空不同于缺列；
- 可用量与父列同版本对账；倒序/正序终态一致；重放指纹一致；
- 错误口径能复现“半份全量被当成全部、另一分区可用量被重算”的事故。
"""

import json
import sqlite3
import sys
from pathlib import Path

import pytest
import sqlite_utils
from sqlite_utils import Database

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import workstation_ledger as wl  # noqa: E402


@pytest.fixture
def ledger_db(tmp_path):
    return Database(str(tmp_path / "ledger.db"))


def run_pipeline(feed, db, scope="test"):
    return wl.run_pipeline(feed, db, scope=scope)


def final_map(result):
    return {state["partition"]: state for state in result["final_states"]}


def test_sqlite_utils_remains_normal_import():
    assert wl.sqlite_utils is sqlite_utils
    assert wl.Database is sqlite_utils.Database
    assert wl.Database.__module__ == "sqlite_utils.db"
    assert Path(sqlite_utils.__file__).resolve().parent == ROOT / "sqlite_utils"


def test_three_batches_arrive_in_reverse_and_only_one_clear():
    feed = wl.reverse_feed()
    assert [batch.seq for batch in feed] == [3, 2, 1]
    assert [batch.arrival_order for batch in feed] == [1, 2, 3]

    clear_events = [
        (batch.batch_no, partition, column)
        for batch in feed
        for partition, columns in batch.clears.items()
        for column in columns
    ]
    assert clear_events == [("PC-20261208-03", "P2", "reserved")]
    assert sum(1 for batch in feed if batch.clears) == 1
    only_clear_batch = next(batch for batch in feed if batch.clears)
    assert only_clear_batch.covers == ["P2"]
    assert only_clear_batch.rows == {"P2": {"reserved": None}}


def test_canonical_final_values_adopted_versions_and_reconcile(ledger_db):
    result = run_pipeline(wl.reverse_feed(), ledger_db)
    final = final_map(result)

    assert final["P1"]["quota"] == 120
    assert final["P1"]["reserved"] == 30
    assert final["P1"]["available"] == 90
    assert final["P1"]["quota_batch"] == "PC-20261208-01"
    assert final["P1"]["reserved_batch"] == "PC-20261208-01"
    assert final["P1"]["reserved_op"] == "set"

    assert final["P2"]["quota"] == 96
    assert final["P2"]["quota_batch"] == "PC-20261208-02"
    assert final["P2"]["reserved"] is None
    assert final["P2"]["reserved_op"] == "clear"
    assert final["P2"]["reserved_batch"] == "PC-20261208-03"
    assert final["P2"]["available"] == 96

    assert result["all_matched"] is True
    assert all(record["matched"] == 1 for record in result["reconciliation"])

    persisted = {row["partition"]: row for row in ledger_db["partition_state"].rows}
    assert persisted["P1"]["available"] == 90
    assert persisted["P2"]["available"] == 96
    assert persisted["P2"]["reserved"] is None
    assert persisted["P2"]["reconcile_ok"] == 1

    recon = list(ledger_db["reconciliation"].rows)
    final_recon = [row for row in recon if row["scope"] == "test"]
    assert {row["partition"]: row["matched"] for row in final_recon} == {"P1": 1, "P2": 1}
    step_recon = [row for row in recon if row["scope"].startswith("step-")]
    assert len(step_recon) == 6  # 3 个版次步骤 × 2 个分区
    assert all(row["matched"] == 1 for row in step_recon)
    p2_final = next(row for row in final_recon if row["partition"] == "P2")
    assert p2_final["quota_batch"] == "PC-20261208-02"
    assert p2_final["reserved_batch"] == "PC-20261208-03"
    assert p2_final["available_recomputed"] == 96


def test_version_step_trace_records_before_after_and_affected():
    result = run_pipeline(wl.reverse_feed(), Database(memory=True))
    steps = result["steps"]
    assert [step["batch"]["seq"] for step in steps] == [1, 2, 3]

    step1, step2, step3 = steps
    assert step1["after"]["P1"]["available"] == 90
    assert step1["after"]["P2"]["available"] == 70

    assert step2["before"]["P2"]["available"] == 70
    assert step2["after"]["P2"]["quota"] == 96
    assert step2["after"]["P2"]["reserved"] == 24
    assert step2["after"]["P2"]["available"] == 72
    # 半份全量不影响 P1
    assert step2["after"]["P1"] == step2["before"]["P1"]

    assert step3["before"]["P2"]["available"] == 72
    assert step3["after"]["P2"]["reserved"] is None
    assert step3["after"]["P2"]["available"] == 96

    untouched = {
        (step["step_no"], item["partition"])
        for step in steps
        for item in step["affected"]
        if item["calc_type"] == "untouched"
    }
    assert (2, "P1") in untouched
    assert (3, "P1") in untouched

    clear_calc = next(
        item
        for step in steps
        if step["step_no"] == 3
        for item in step["affected"]
        if item["partition"] == "P2"
    )
    assert clear_calc["calc_type"] == "available_changed"
    assert clear_calc["before_available"] == 72
    assert clear_calc["after_available"] == 96
    assert "清空" in clear_calc["detail"]


def test_reverse_and_chronological_arrival_have_identical_projection():
    reverse_db = Database(memory=True)
    reverse_result = run_pipeline(wl.reverse_feed(), reverse_db)
    reverse_signature = wl.projection_signature(reverse_db)

    chronological_db = Database(memory=True)
    chronological_result = run_pipeline(wl.chronological_feed(), chronological_db)
    chronological_signature = wl.projection_signature(chronological_db)

    assert reverse_signature == chronological_signature
    assert [state["available"] for state in reverse_result["final_states"]] == [90, 96]
    assert [
        state["available"] for state in chronological_result["final_states"]
    ] == [90, 96]


def test_partial_full_covers_only_listed_partition():
    baseline = wl.Batch(
        "B1", 1, 1, "齐全基线", "full", True, ["P1", "P2"],
        {
            "P1": {"quota": 100, "reserved": 10},
            "P2": {"quota": 80, "reserved": 5},
        },
    )
    half_full = wl.Batch(
        "B2", 2, 2, "P2 半份全量", "full", False, ["P2"],
        {"P2": {"quota": 99, "reserved": 7}},
    )
    result = run_pipeline([baseline, half_full], Database(memory=True))
    final = final_map(result)

    assert (final["P1"]["quota"], final["P1"]["reserved"], final["P1"]["available"]) == (
        100, 10, 90
    )
    assert final["P1"]["quota_batch"] == "B1"
    assert (final["P2"]["quota"], final["P2"]["reserved"], final["P2"]["available"]) == (
        99, 7, 92
    )
    assert all(
        decision["batch_no"] == "B1"
        for decision in result["decisions"]
        if decision["partition"] == "P1"
    )


def test_missing_column_default_only_for_provable_complete_full():
    baseline = wl.Batch(
        "B1", 1, 1, "齐全基线", "full", True, ["P1", "P2"],
        {
            "P1": {"quota": 100, "reserved": 10},
            "P2": {"quota": 80, "reserved": 5},
        },
    )

    # 半份全量缺 reserved 列：不得按缺省 0，旧预留保留。
    partial_missing_reserved = wl.Batch(
        "B2", 2, 2, "P2 仅额定列", "full", False, ["P2"],
        {"P2": {"quota": 99}},
    )
    result = run_pipeline(
        [baseline, partial_missing_reserved], Database(memory=True)
    )
    final = final_map(result)
    assert final["P2"]["reserved"] == 5
    assert final["P2"]["reserved_batch"] == "B1"
    assert final["P2"]["available"] == 94
    assert not any(
        decision["batch_no"] == "B2"
        and decision["partition"] == "P2"
        and decision["column_name"] == "reserved"
        for decision in result["decisions"]
    )

    # 可证齐全全量缺 reserved：允许解释为缺省 0，并标记来源。
    complete_missing_column = wl.Batch(
        "B3", 3, 3, "齐全全量缺预留列", "full", True, ["P1", "P2"],
        {"P1": {"quota": 110}, "P2": {"quota": 100, "reserved": 7}},
    )
    result = run_pipeline(
        [baseline, partial_missing_reserved, complete_missing_column],
        Database(memory=True),
    )
    final = final_map(result)
    default_decision = next(
        decision
        for decision in result["decisions"]
        if decision["batch_no"] == "B3"
        and decision["partition"] == "P1"
        and decision["column_name"] == "reserved"
    )
    assert default_decision["op"] == "default"
    assert default_decision["value"] == 0
    assert default_decision["provenance"] == "complete_full_default"
    assert final["P1"]["reserved"] == 0
    assert final["P1"]["available"] == 110

    # 自称 manifest_complete 但覆盖分区不等于注册表全集，仍不可按齐全处理。
    fake_complete = wl.Batch(
        "B4", 4, 4, "只覆盖 P1 却自称齐全", "full", True, ["P1"],
        {"P1": {"quota": 120}},
    )
    result = run_pipeline([baseline, fake_complete], Database(memory=True))
    final = final_map(result)
    assert final["P1"]["quota"] == 120
    assert final["P1"]["reserved"] == 10
    assert final["P1"]["reserved_batch"] == "B1"


def test_explicit_clear_differs_from_omitted_column():
    baseline = wl.Batch(
        "B1", 1, 1, "基线", "full", True, ["P1", "P2"],
        {"P2": {"quota": 90, "reserved": 20}},
    )
    clear_batch = wl.Batch(
        "B2", 2, 2, "显式清空 P2 预留", "delta", False, ["P2"],
        {"P2": {"reserved": None}},
        {"P2": ["reserved"]},
    )
    result = run_pipeline([baseline, clear_batch], Database(memory=True))
    p2 = final_map(result)["P2"]
    assert p2["reserved"] is None
    assert p2["reserved_op"] == "clear"
    assert p2["reserved_batch"] == "B2"
    assert p2["available"] == 90

    quota_only_delta = wl.Batch(
        "B2", 2, 2, "只改额定列", "delta", False, ["P2"],
        {"P2": {"quota": 95}},
    )
    result = run_pipeline([baseline, quota_only_delta], Database(memory=True))
    p2 = final_map(result)["P2"]
    assert p2["quota"] == 95
    assert p2["quota_batch"] == "B2"
    assert p2["reserved"] == 20
    assert p2["reserved_batch"] == "B1"
    assert p2["available"] == 75


def test_replay_from_landed_batch_records_has_same_fingerprint(tmp_path):
    primary = Database(str(tmp_path / "primary.db"))
    run_pipeline(wl.reverse_feed(), primary)
    primary_fingerprint = wl.fingerprint(primary)

    landed = wl.batches_from_db(primary)
    assert [batch.batch_no for batch in landed] == [
        "PC-20261208-03",
        "PC-20261208-02",
        "PC-20261208-01",
    ]

    replay = Database(str(tmp_path / "replay.db"))
    run_pipeline(landed, replay)
    replay_fingerprint = wl.fingerprint(replay)

    assert replay_fingerprint == primary_fingerprint
    primary.close()
    replay.close()


def test_duplicate_batch_number_fails_and_rolls_back_its_transaction(ledger_db):
    feed = wl.reverse_feed()
    run_pipeline(feed[:1], ledger_db)
    duplicate = wl.reverse_feed()[:1]  # 与第一批同批号 PC-20261208-03
    with pytest.raises(sqlite3.IntegrityError):
        run_pipeline(duplicate, ledger_db)

    assert ledger_db.execute("SELECT COUNT(*) FROM batch").fetchone()[0] == 1
    assert ledger_db.execute("SELECT COUNT(*) FROM cell_adoption").fetchone()[0] == 1


def test_naive_contrast_reproduces_other_partition_recompute():
    buggy = wl.naive_buggy_contrast(wl.build_batches())
    assert buggy["final"]["P1"] == {
        "quota": 0,
        "reserved": 0,
        "available": 0,
        "source": "缺省0",
    }
    assert buggy["final"]["P2"]["available"] == 96

    half_step = next(
        step for step in buggy["steps"] if step["batch_no"] == "PC-20261208-02"
    )
    assert half_step["before"]["P1"]["available"] == 90
    assert half_step["after"]["P1"]["available"] == 0
    assert half_step["after"]["P2"]["available"] == 72


def test_run_all_end_to_end_writes_report_and_replay_passes(tmp_path):
    data_dir = tmp_path / "data"
    output_dir = tmp_path / "outputs"
    report = wl.run_all(data_dir=data_dir, output_dir=output_dir)

    assert report["replay"]["consistent"] is True
    assert report["order_independence"]["consistent"] is True
    assert report["reconciliation"]["all_matched"] is True
    assert report["replay"]["canonical_fingerprint"] == report["replay"]["replay_fingerprint"]

    assert (data_dir / "PC-20261208-01.json").exists()
    assert (data_dir / "PC-20261208-02.json").exists()
    assert (data_dir / "PC-20261208-03.json").exists()
    assert (output_dir / "report.json").exists()
    assert (output_dir / "report.md").exists()
    assert (output_dir / "workstation_ledger.db").exists()
    assert (output_dir / "replay_workstation_ledger.db").exists()

    markdown = (output_dir / "report.md").read_text(encoding="utf-8")
    for token in (
        "GSB1109-PERSONAL-62850",
        "入库前后值",
        "采用版次",
        "实际受影响计算",
        "同版本对账",
        "重放一致性",
        "PC-20261208-03",
        "NULL·已清空",
        "半份全量",
    ):
        assert token in markdown

    structured = json.loads((output_dir / "report.json").read_text(encoding="utf-8"))
    assert structured["final_state"][0]["partition"] == "P1"
    assert structured["final_state"][0]["available"] == 90
