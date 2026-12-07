"""内置四阶段场景：把任务叙述落成可执行、可断言的汇报时间线。

运行 ``python -m test_daily_report.cli scenario`` 或调用
:func:`run_scenario` 即可复现：

T0  job 11(Linux 失败) + job 21(Windows 通过) → 首份摘要一过一失败；
T1  job 12 替代 11、成功但制品半份 → Linux 新执行待齐，旧失败留 11 历史；
T2  job 12 齐件 → 两个平台各一条通过；
T3  job 11 完整制品迟到 + 重投 job 12 同版 + 第二项通过摘要 → 仍各一条且可核对；
T4  无 job 归属的同名明细 → 单独待核，不进平台。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .ingest import ReportStore
from .model import DailyReport, IngestResult
from .reconcile import build_daily_report
from .render import render_markdown

SCENARIO_DATA_DIR = Path(__file__).resolve().parent / "scenario_data"
FIXED_GENERATED_AT = "2026-12-08T08:00:00Z"


@dataclass
class CheckResult:
    stage: str
    name: str
    ok: bool
    detail: str = ""

    def line(self) -> str:
        mark = "PASS" if self.ok else "FAIL"
        suffix = f" — {self.detail}" if self.detail and not self.ok else ""
        return f"[{mark}] {self.stage} :: {self.name}{suffix}"


@dataclass
class StageResult:
    stage_id: str
    title: str
    report: DailyReport
    markdown: str
    checks: list[CheckResult] = field(default_factory=list)
    ingest_results: list[IngestResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)


@dataclass
class ScenarioResult:
    timeline_path: Path
    stages: list[StageResult]

    @property
    def checks(self) -> list[CheckResult]:
        return [check for stage in self.stages for check in stage.checks]

    @property
    def ok(self) -> bool:
        return all(stage.ok for stage in self.stages)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _check(stage: str, name: str, condition: bool, detail: str = "") -> CheckResult:
    return CheckResult(stage=stage, name=name, ok=bool(condition), detail=detail)


def _load_unattributed(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("items", "entries", "details", "cases"):
            if isinstance(raw.get(key), list):
                return [item for item in raw[key] if isinstance(item, dict)]
        return [raw]
    return []


def _run_checks(
    stage_id: str,
    report: DailyReport,
    store: ReportStore,
    ingest_results: list[IngestResult],
    markdown: str = "",
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    linux = report.platforms.get("linux")
    windows = report.platforms.get("windows")

    if stage_id == "t0_first_summary":
        snapshot = report.summary_snapshots[-1]
        checks.append(
            _check(
                stage_id,
                "首份摘要原样保留：1 失败 7 通过，build_ids=[11]/[21]",
                len(report.summary_snapshots) == 1
                and snapshot.payload["total"]["failed"] == 1
                and snapshot.payload["total"]["success"] == 7
                and {
                    bid
                    for suite in snapshot.suites()
                    for bid in suite.get("build_ids") or []
                }
                == {11, 21},
                f"total={snapshot.payload.get('total')}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "Linux 平台栏采纳 job 11 且结论失败（1 失败/3 通过）",
                linux is not None
                and linux.state == "failed"
                and linux.adopted_job_ids == [11]
                and (linux.counts.failed, linux.counts.success, linux.counts.total)
                == (1, 3, 4),
                f"linux={linux.to_dict() if linux else None}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "Windows 平台栏采纳 job 21 且全部通过（4/4）",
                windows is not None
                and windows.state == "passed"
                and windows.adopted_job_ids == [21]
                and (windows.counts.success, windows.counts.total) == (4, 4),
                f"windows={windows.to_dict() if windows else None}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "平台结论与首份摘要核对一致（一过一失败）",
                report.reconciliation is not None
                and report.reconciliation.aligned is True,
                f"reconciliation={report.reconciliation.to_dict() if report.reconciliation else None}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "此时无待核条目",
                len(report.pending) == 0,
                f"pending={len(report.pending)}",
            )
        )

    elif stage_id == "t1_replacement_half":
        run = linux.runs[0] if linux and linux.runs else None
        checks.append(
            _check(
                stage_id,
                "Linux 平台栏转为待齐，不采纳半份 job 12（计数为 0）",
                linux is not None
                and linux.state == "pending"
                and linux.adopted_job_ids == []
                and linux.counts.total == 0,
                f"linux={linux.to_dict() if linux else None}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "逻辑运行标记新执行 job 12 未齐，上一完整执行是 job 11",
                run is not None
                and run.state == "awaiting_completion"
                and run.head_job_id == 12
                and run.last_complete_job_id == 11
                and "未齐" in run.reason,
                f"run={run.to_dict() if run else None}",
            )
        )
        record_12 = store.executions.get(12)
        checks.append(
            _check(
                stage_id,
                "job 12 半份制品只含 check 部分（2 条），齐件标志为假",
                record_12 is not None
                and record_12.complete is False
                and record_12.present_parts == ["check"]
                and record_12.counts().total == 2,
                f"record12={record_12.to_dict() if record_12 else None}",
            )
        )
        record_11 = store.executions.get(11)
        checks.append(
            _check(
                stage_id,
                "旧失败 job 11 完整留在历史中且处置为已被替代",
                record_11 is not None
                and record_11.complete is True
                and record_11.verdict == "failed"
                and report.dispositions.get(11) == "superseded_history",
                f"disp11={report.dispositions.get(11)} verdict={record_11.verdict if record_11 else None}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "job 12 处置为当前头部但制品未齐",
                report.dispositions.get(12) == "head_incomplete",
                f"disp12={report.dispositions.get(12)}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "Windows 不受影响，仍采纳 job 21 通过",
                windows is not None
                and windows.state == "passed"
                and windows.adopted_job_ids == [21],
                f"windows={windows.to_dict() if windows else None}",
            )
        )
        adopted_cases = sum(column.counts.total for column in report.platforms.values())
        checks.append(
            _check(
                stage_id,
                "平台只统计已采纳明细：此刻仅 job 21 的 4 条，半份 12 与旧 11 均不计入",
                adopted_cases == 4,
                f"adopted_cases={adopted_cases}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "摘要仍是首份快照且数字未被回改",
                len(report.summary_snapshots) == 1
                and report.summary_snapshots[0].payload["total"]["failed"] == 1,
            )
        )

    elif stage_id == "t2_complete":
        run = linux.runs[0] if linux and linux.runs else None
        checks.append(
            _check(
                stage_id,
                "job 12 齐件后 Linux 采纳 job 12 且 4/4 通过",
                linux is not None
                and linux.state == "passed"
                and linux.adopted_job_ids == [12]
                and (linux.counts.success, linux.counts.failed, linux.counts.total)
                == (4, 0, 4)
                and run is not None
                and run.adopted is not None
                and run.adopted.version == "12-artifacts-complete-v2",
                f"linux={linux.to_dict() if linux else None}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "两个平台各一条通过（采纳 job 为 12 与 21，每平台仅一条）",
                linux is not None
                and windows is not None
                and linux.state == "passed"
                and windows.state == "passed"
                and len(linux.adopted_job_ids) == 1
                and len(windows.adopted_job_ids) == 1
                and sorted(linux.adopted_job_ids + windows.adopted_job_ids) == [12, 21],
            )
        )
        checks.append(
            _check(
                stage_id,
                "处置更新：job 12 当前采纳，job 11 留档历史",
                report.dispositions.get(12) == "adopted"
                and report.dispositions.get(11) == "superseded_history",
                f"dispositions={report.dispositions}",
            )
        )
        checks.append(_check(stage_id, "仍无待核条目", len(report.pending) == 0))
        rebuilt = build_daily_report(
            store, pipeline_id=report.pipeline_id, generated_at=FIXED_GENERATED_AT
        )
        checks.append(
            _check(
                stage_id,
                "同一存储重复构建日报结果完全一致（过程幂等）",
                rebuilt.to_dict() == report.to_dict(),
            )
        )

    elif stage_id == "t3_late_and_repush":
        record_11 = store.executions.get(11)
        record_12 = store.executions.get(12)
        repush_duplicate = any(result.duplicate for result in ingest_results)
        checks.append(
            _check(
                stage_id,
                "job 11 完整迟到制品更新了 job 11 记录但不改变 Linux 采纳",
                record_11 is not None
                and record_11.version == "11-complete-late-v2"
                and record_11.complete is True
                and report.dispositions.get(11) == "superseded_history"
                and linux is not None
                and linux.adopted_job_ids == [12],
                f"record11={record_11.version if record_11 else None} disp={report.dispositions.get(11)}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "重投 job 12 同版被识别为幂等重复且投递计数为 2",
                repush_duplicate
                and record_12 is not None
                and record_12.version == "12-artifacts-complete-v2"
                and record_12.delivery_count == 2
                and record_12.counts().total == 4,
                f"ingest={[(r.job_id, r.duplicate, r.version) for r in ingest_results]} "
                f"delivery_count={record_12.delivery_count if record_12 else None}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "两个平台仍各一条通过，平台计数为 12 的 4 条 + 21 的 4 条（不复活 11、不重复 12）",
                linux is not None
                and windows is not None
                and linux.state == "passed"
                and windows.state == "passed"
                and linux.adopted_job_ids == [12]
                and windows.adopted_job_ids == [21]
                and linux.counts.total == 4
                and windows.counts.total == 4
                and sum(column.counts.total for column in report.platforms.values())
                == 8,
                f"linux={linux.counts.to_dict() if linux else None} windows={windows.counts.to_dict() if windows else None}",
            )
        )
        snapshot = report.summary_snapshots[-1]
        check = report.reconciliation
        checks.append(
            _check(
                stage_id,
                "后来的两项通过摘要（build_ids=[12,21]，8/8 通过）原样成为最新快照",
                len(report.summary_snapshots) == 2
                and snapshot.sequence == 2
                and snapshot.payload["total"]["success"] == 8
                and snapshot.payload["total"]["failed"] == 0
                and sorted(
                    bid
                    for suite in snapshot.suites()
                    for bid in suite.get("build_ids") or []
                )
                == [12, 21],
            )
        )
        checks.append(
            _check(
                stage_id,
                "平台栏与第二项通过摘要核对对齐（12↔Linux、21↔Windows 方向一致）",
                check is not None
                and check.aligned is True
                and check.summary_sequence == 2
                and sorted(check.adopted_job_ids) == [12, 21]
                and sorted(check.summary_build_ids) == [12, 21]
                and all(
                    item.get("matches") is not False
                    for item in check.items
                    if item.get("job_id") in (12, 21)
                ),
                f"reconciliation={check.to_dict() if check else None}",
            )
        )

    elif stage_id == "t4_unattributed":
        item = report.pending[0] if report.pending else None
        candidate_jobs = sorted(
            candidate["job_id"]
            for candidate in (item.name_match_candidates if item else [])
        )
        checks.append(
            _check(
                stage_id,
                "无 job 归属的同名明细单独进入待核（套件 check / 用例 linux-check-lint）",
                len(report.pending) == 1
                and item is not None
                and item.kind == "missing_job_attribution"
                and item.job_id is None
                and item.suite_name == "check"
                and item.case_name == "linux-check-lint",
                f"pending={[p.to_dict() for p in report.pending]}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "同名匹配仅作提示：同时命中 job 11（失败）与 job 12（通过），不自动归因",
                candidate_jobs == [11, 12],
                f"candidates={candidate_jobs}",
            )
        )
        checks.append(
            _check(
                stage_id,
                "待核条目不改变平台栏：Linux 仍采纳 12 的 4/4，Windows 仍采纳 21 的 4/4",
                linux is not None
                and windows is not None
                and linux.adopted_job_ids == [12]
                and windows.adopted_job_ids == [21]
                and (linux.counts.success, linux.counts.total) == (4, 4)
                and (windows.counts.success, windows.counts.total) == (4, 4)
                and sum(column.counts.total for column in report.platforms.values())
                == 8,
            )
        )
        checks.append(
            _check(
                stage_id,
                "最终日报 Markdown 含独立待核小节与同名候选",
                "待核明细" in markdown
                and "linux-check-lint" in markdown
                and "job 11" in markdown
                and "job 12" in markdown,
            )
        )

    return checks


def run_scenario(data_dir: Optional[Path | str] = None) -> ScenarioResult:
    """播放完整四阶段时间线并运行全部验收检查。"""
    base = Path(data_dir) if data_dir is not None else SCENARIO_DATA_DIR
    timeline_path = base / "timeline.json"
    timeline = _load_json(timeline_path)
    pipeline_id = timeline.get("pipeline_id")

    store = ReportStore()
    stage_results: list[StageResult] = []

    for stage in timeline["stages"]:
        ingest_results: list[IngestResult] = []
        for event in stage.get("events", []):
            event_type = event.get("type")
            if event_type == "index_entry":
                store.upsert_index_entry(event["entry"])
            elif event_type == "job_report":
                payload = _load_json(base / event["file"])
                result = store.ingest_job_report(
                    int(event["job_id"]),
                    payload,
                    version=event.get("version"),
                    complete=event.get("complete"),
                    job_status=event.get("job_status"),
                )
                ingest_results.append(result)
            elif event_type == "summary":
                payload = _load_json(base / event["file"])
                store.ingest_summary(payload, published_at=event.get("published_at"))
            elif event_type == "unattributed":
                payload = _load_json(base / event["file"])
                for raw in _load_unattributed(payload):
                    store.ingest_unattributed_item(raw)
            else:
                raise ValueError(f"未知时间线事件类型: {event_type!r}")

        report = build_daily_report(
            store,
            pipeline_id=str(pipeline_id) if pipeline_id else None,
            generated_at=FIXED_GENERATED_AT,
        )
        markdown = render_markdown(
            report, title=f"GitLab 流水线 {pipeline_id} 测试日报（{stage['id']}）"
        )
        checks = _run_checks(stage["id"], report, store, ingest_results, markdown)
        if stage["id"] == "t1_replacement_half":
            checks.append(
                _check(
                    stage["id"],
                    "日报 Markdown 明确展示新执行未齐与旧失败历史",
                    "尚未齐件" in markdown
                    and "superseded" not in markdown
                    and "已被替代" in markdown,
                )
            )
        stage_results.append(
            StageResult(
                stage_id=stage["id"],
                title=stage.get("title", stage["id"]),
                report=report,
                markdown=markdown,
                checks=checks,
                ingest_results=ingest_results,
            )
        )

    return ScenarioResult(timeline_path=timeline_path, stages=stage_results)


def format_scenario_report(
    result: ScenarioResult, *, final_markdown: bool = False
) -> str:
    lines = ["测试日报汇报过程 · 四阶段场景自检", "=" * 60]
    for stage in result.stages:
        lines.append("")
        lines.append(f"● {stage.stage_id} — {stage.title}")
        for check in stage.checks:
            lines.append("  " + check.line())
    lines.append("")
    lines.append("总体结果: " + ("全部检查通过 ✅" if result.ok else "存在失败检查 ❌"))
    if final_markdown and result.stages:
        lines.append("")
        lines.append("=" * 60)
        lines.append("最终阶段日报 Markdown（T4）")
        lines.append("=" * 60)
        lines.append(result.stages[-1].markdown)
    return "\n".join(lines)
