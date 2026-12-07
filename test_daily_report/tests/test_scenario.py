"""四阶段场景的 pytest 验收：场景自带的全部检查点必须通过。"""

from __future__ import annotations

import pytest

from test_daily_report.cli import main
from test_daily_report.scenario import run_scenario


def test_builtin_scenario_all_checkpoints_pass() -> None:
    result = run_scenario()
    failed = [check for check in result.checks if not check.ok]
    assert not failed, "\n".join(check.line() for check in failed)
    assert result.ok
    assert [stage.stage_id for stage in result.stages] == [
        "t0_first_summary",
        "t1_replacement_half",
        "t2_complete",
        "t3_late_and_repush",
        "t4_unattributed",
    ]


def test_t0_first_summary_one_pass_one_fail() -> None:
    stage = run_scenario().stages[0]
    report = stage.report
    assert report.platforms["linux"].adopted_job_ids == [11]
    assert report.platforms["linux"].state == "failed"
    assert report.platforms["windows"].adopted_job_ids == [21]
    assert report.platforms["windows"].state == "passed"
    assert report.summary_snapshots[0].payload["total"]["failed"] == 1
    assert report.reconciliation is not None and report.reconciliation.aligned


def test_t1_half_artifact_holds_linux_pending_and_keeps_history() -> None:
    stage = run_scenario().stages[1]
    report = stage.report
    linux = report.platforms["linux"]
    assert linux.state == "pending"
    assert linux.adopted_job_ids == []
    assert linux.counts.total == 0
    run = linux.runs[0]
    assert run.state == "awaiting_completion"
    assert run.head_job_id == 12
    assert run.last_complete_job_id == 11
    assert report.dispositions[11] == "superseded_history"
    assert report.dispositions[12] == "head_incomplete"
    history_11 = next(
        execution for execution in report.executions if execution.job_id == 11
    )
    assert history_11.verdict == "failed"
    assert history_11.complete is True


def test_t2_complete_artifacts_give_one_pass_per_platform() -> None:
    stage = run_scenario().stages[2]
    report = stage.report
    assert report.platforms["linux"].adopted_job_ids == [12]
    assert report.platforms["linux"].state == "passed"
    assert report.platforms["windows"].adopted_job_ids == [21]
    assert report.platforms["windows"].state == "passed"
    assert report.dispositions[12] == "adopted"
    assert report.dispositions[11] == "superseded_history"


def test_t3_late_11_and_repush_12_stay_one_row_per_platform() -> None:
    result = run_scenario()
    stage = result.stages[3]
    report = stage.report
    store_stage_ingest = stage.ingest_results
    assert any(
        result.duplicate and result.job_id == 12 for result in store_stage_ingest
    )
    assert report.platforms["linux"].adopted_job_ids == [12]
    assert report.platforms["windows"].adopted_job_ids == [21]
    assert sum(column.counts.total for column in report.platforms.values()) == 8
    assert report.reconciliation is not None and report.reconciliation.aligned
    assert report.summary_snapshots[-1].payload["total"]["success"] == 8


def test_t4_unattributed_same_name_is_quarantined_separately() -> None:
    stage = run_scenario().stages[4]
    report = stage.report
    assert len(report.pending) == 1
    item = report.pending[0]
    assert item.kind == "missing_job_attribution"
    assert item.job_id is None
    assert item.suite_name == "check"
    assert item.case_name == "linux-check-lint"
    assert sorted(candidate["job_id"] for candidate in item.name_match_candidates) == [
        11,
        12,
    ]
    assert report.platforms["linux"].counts.success == 4
    assert report.platforms["windows"].counts.success == 4


def test_cli_scenario_command_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["scenario"]) == 0
    output = capsys.readouterr().out
    assert "全部检查通过" in output
