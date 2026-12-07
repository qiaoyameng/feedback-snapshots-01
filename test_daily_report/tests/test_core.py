"""对账过程的细粒度单元测试：用最小内联夹具验证口径规则。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from test_daily_report.index import ArtifactIndex, load_index
from test_daily_report.ingest import ReportStore
from test_daily_report.model import PendingItem, normalize_platform
from test_daily_report.reconcile import build_daily_report
from test_daily_report.render import render_json, render_markdown

DATA_DIR = Path(__file__).resolve().parent.parent / "scenario_data"


def _report_payload(
    cases: list[tuple[str, str]], *, suite: str = "check"
) -> dict[str, Any]:
    return {
        "version": "v1",
        "job_status": "success",
        "test_suites": [
            {
                "name": suite,
                "test_cases": [
                    {
                        "status": status,
                        "name": name,
                        "classname": "x." + name.replace("-", "_"),
                    }
                    for name, status in cases
                ],
            }
        ],
    }


def test_platform_alias_normalization() -> None:
    assert normalize_platform("Linux") == "linux"
    assert normalize_platform("WINDOWS") == "windows"
    assert normalize_platform("Win") == "windows"
    assert normalize_platform("ubuntu-22.04") == "linux"


def test_load_shipped_index_and_chain_order() -> None:
    index = load_index(DATA_DIR / "artifact_index.json")
    assert len(index) == 3
    assert index.require(11).platform == "linux"
    assert index.require(21).platform == "windows"
    assert index.require(12).replaces == 11
    groups = index.runs()
    linux_chain = index.chain(groups[("linux", "build/check")])
    assert [entry.job_id for entry in linux_chain] == [11, 12]
    assert [entry.job_id for entry in groups[("windows", "build/check")]] == [21]


def test_index_accepts_job_keyed_mapping() -> None:
    index = load_index(
        {
            "7": {"platform": "linux", "logical_run": "nightly", "replaces": None},
            "8": {"platform": "linux", "logical_run": "nightly", "replaces": 7},
        }
    )
    assert index.require(7).job_id == 7
    chain = index.chain(index.runs()[("linux", "nightly")])
    assert [entry.job_id for entry in chain] == [7, 8]


def test_unattributed_name_only_entry_goes_to_pending_and_not_platform() -> None:
    store = ReportStore(index=ArtifactIndex())
    store.upsert_index_entry({"job_id": 1, "platform": "linux", "logical_run": "run"})
    store.ingest_job_report(1, _report_payload([("a", "success"), ("b", "failed")]))
    store.ingest_unattributed_item(
        {"suite_name": "check", "case_name": "a", "status": "success"}
    )

    report = build_daily_report(store)
    assert report.platforms["linux"].adopted_job_ids == [1]
    assert report.platforms["linux"].counts.failed == 1
    assert len(report.pending) == 1
    assert report.pending[0].kind == "missing_job_attribution"
    assert report.pending[0].name_match_candidates[0]["job_id"] == 1
    # 同名提示存在，但平台计数没有因为待核条目增加。
    assert report.platforms["linux"].counts.total == 2


def test_report_for_unknown_index_job_is_quarantined() -> None:
    store = ReportStore()
    result = store.ingest_job_report(999, _report_payload([("a", "success")]))
    assert result.accepted is False
    assert result.reason == "index_missing_job"
    assert isinstance(store.pending[0], PendingItem)
    assert store.pending[0].kind == "unindexed_job"
    report = build_daily_report(store)
    assert report.platforms == {}
    assert any("999" in warning for warning in report.warnings)


def test_replacement_switch_and_superseded_history() -> None:
    store = ReportStore()
    store.upsert_index_entry({"job_id": 1, "platform": "linux", "logical_run": "run"})
    store.ingest_job_report(
        1, _report_payload([("old-case", "failed")]), version="old-v1"
    )

    first = build_daily_report(store)
    assert first.platforms["linux"].state == "failed"
    assert first.platforms["linux"].adopted_job_ids == [1]

    # 替代关系与新执行随同一时点登记：head 变为 job 2。
    store.upsert_index_entry(
        {"job_id": 2, "platform": "linux", "logical_run": "run", "replaces": 1}
    )
    store.ingest_job_report(
        2,
        _report_payload([("old-case", "success"), ("new-case", "success")]),
        version="new-v1",
    )
    second = build_daily_report(store)
    assert second.platforms["linux"].state == "passed"
    assert second.platforms["linux"].adopted_job_ids == [2]
    assert second.dispositions[1] == "superseded_history"
    assert second.dispositions[2] == "adopted"
    # 旧失败执行仍在历史中且数字保留。
    old = next(e for e in second.executions if e.job_id == 1)
    assert old.verdict == "failed" and old.counts().failed == 1


def test_incomplete_head_blocks_adoption_until_complete() -> None:
    store = ReportStore()
    store.upsert_index_entry(
        {
            "job_id": 1,
            "platform": "linux",
            "logical_run": "run",
            "expected_parts": ["build", "check"],
        }
    )
    store.upsert_index_entry(
        {
            "job_id": 2,
            "platform": "linux",
            "logical_run": "run",
            "replaces": 1,
            "expected_parts": ["build", "check"],
        }
    )
    store.ingest_job_report(1, _report_payload([("old", "failed")]), version="old")
    half = {
        "version": "new-half",
        "complete": False,
        "expected_parts": ["build", "check"],
        "parts": [{"part": "check", "report": _report_payload([("x", "success")])}],
    }
    store.ingest_job_report(2, half)
    pending_report = build_daily_report(store)
    linux = pending_report.platforms["linux"]
    assert linux.state == "pending"
    assert linux.adopted_job_ids == []
    assert linux.counts.total == 0
    assert linux.runs[0].last_complete_job_id == 1

    complete = {
        "version": "new-full",
        "complete": True,
        "expected_parts": ["build", "check"],
        "parts": [
            {
                "part": "build",
                "report": _report_payload([("b", "success")], suite="build"),
            },
            {
                "part": "check",
                "report": _report_payload([("x", "success")], suite="check"),
            },
        ],
    }
    store.ingest_job_report(2, complete)
    ready = build_daily_report(store)
    assert ready.platforms["linux"].state == "passed"
    assert ready.platforms["linux"].adopted_job_ids == [2]
    assert ready.platforms["linux"].counts.total == 2


def test_same_version_repush_is_idempotent() -> None:
    store = ReportStore()
    store.upsert_index_entry({"job_id": 12, "platform": "linux", "logical_run": "run"})
    payload = _report_payload([("a", "success"), ("b", "success")])
    first = store.ingest_job_report(12, payload, version="ver-1")
    second = store.ingest_job_report(
        12, json.loads(json.dumps(payload)), version="ver-1"
    )
    assert first.duplicate is False
    assert second.duplicate is True
    record = store.executions[12]
    assert record.delivery_count == 2
    assert record.counts().total == 2
    report = build_daily_report(store)
    assert report.platforms["linux"].counts.total == 2
    assert len(report.executions) == 1


def test_summary_snapshot_is_never_rewritten() -> None:
    store = ReportStore()
    store.ingest_summary(
        {"total": {"count": 2, "success": 1, "failed": 1}, "test_suites": []}
    )
    snapshot = json.dumps(store.summaries[0].payload, sort_keys=True)
    build_daily_report(store)
    assert json.dumps(store.summaries[0].payload, sort_keys=True) == snapshot


def test_report_dict_is_json_serializable_and_markdown_has_sections() -> None:
    from test_daily_report.scenario import run_scenario

    final_report = run_scenario().stages[-1].report
    encoded = json.dumps(final_report.to_dict(), ensure_ascii=False)
    assert "pending_verification" in encoded
    markdown = render_markdown(final_report)
    for heading in (
        "测试日报",
        "test_report_summary",
        "平台栏",
        "执行历史",
        "待核明细",
        "核对",
    ):
        assert heading in markdown
    assert render_json(final_report).startswith("{")


def test_cli_build_from_shipped_final_like_data_dir(tmp_path: Path) -> None:
    # 用包内夹具拼一个最小 data-dir，验证 build 子命令的目录加载约定。
    import shutil

    from test_daily_report.cli import main

    data_dir = tmp_path / "data"
    (data_dir / "summaries").mkdir(parents=True)
    (data_dir / "jobs").mkdir()
    shutil.copy(DATA_DIR / "artifact_index.json", data_dir / "artifact_index.json")
    shutil.copy(
        DATA_DIR / "summaries" / "summary_2_two_passes.json",
        data_dir / "summaries" / "s2.json",
    )
    shutil.copy(
        DATA_DIR / "jobs" / "job_12_complete_v2.json", data_dir / "jobs" / "job_12.json"
    )
    shutil.copy(
        DATA_DIR / "jobs" / "job_21_passed.json", data_dir / "jobs" / "job_21.json"
    )
    shutil.copy(
        DATA_DIR / "unattributed_same_name.json", data_dir / "unattributed.json"
    )
    out_md = tmp_path / "report.md"
    assert (
        main(
            [
                "build",
                "--data-dir",
                str(data_dir),
                "--pipeline",
                "p-1",
                "--out",
                str(out_md),
            ]
        )
        == 0
    )
    content = out_md.read_text(encoding="utf-8")
    assert "job 12" in content and "job 21" in content
    assert "linux-check-lint" in content and "待核明细" in content
