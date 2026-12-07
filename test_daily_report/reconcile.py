"""汇报对账核心：索引归因 + 齐件闸门 + 替代链采纳 + 摘要核对。

输入是 :class:`~test_daily_report.ingest.ReportStore` 的当前状态，
输出结构化的 :class:`~test_daily_report.model.DailyReport`。
整个过程是纯函数式的：同样的存储状态必然得到同样的日报，
重复构建不会产生重复条目。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Optional

from .ingest import ReportStore
from .model import (
    DISPOSITION_ADOPTED,
    DISPOSITION_HEAD_INCOMPLETE,
    DISPOSITION_SUPERSEDED,
    DISPOSITION_UNINDEXED,
    PLATFORM_EMPTY,
    PLATFORM_FAILED,
    PLATFORM_PASSED,
    PLATFORM_PENDING,
    STATE_ADOPTED,
    STATE_AWAITING_COMPLETION,
    STATE_CHAIN_CONFLICT,
    STATE_NO_ARTIFACTS,
    AdoptedExecution,
    CaseCounts,
    DailyReport,
    ExecutionRecord,
    LogicalRunReport,
    PendingItem,
    PlatformColumn,
    ReconciliationCheck,
    SummarySnapshot,
    normalize_platform,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _attach_name_candidates(
    pending: list[PendingItem], executions: dict[int, ExecutionRecord]
) -> None:
    """为无归属条目按 ``(套件名, 用例名)`` 找同名归因条目。

    仅作“疑似同名”提示，绝不据此自动归因或计入平台。
    """
    index_by_name: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for execution in executions.values():
        for suite in execution.suites:
            for case in suite.cases:
                index_by_name[(suite.name.strip(), case.name.strip())].append(
                    {
                        "job_id": execution.job_id,
                        "platform": execution.platform,
                        "logical_run": execution.logical_run,
                        "status": case.status,
                        "complete": execution.complete,
                        "version": execution.version,
                    }
                )
    for item in pending:
        if (
            item.kind != "missing_job_attribution"
            or not item.suite_name
            or not item.case_name
        ):
            continue
        item.name_match_candidates = index_by_name.get(
            (item.suite_name.strip(), item.case_name.strip()), []
        )


def _build_run_report(
    platform: str,
    logical_run: str,
    chain_entries: list[Any],
    executions: dict[int, ExecutionRecord],
    warnings: list[str],
) -> LogicalRunReport:
    chain_job_ids = [entry.job_id for entry in chain_entries]
    head_entry = chain_entries[-1]
    head_job_id = head_entry.job_id

    # 替代链完整性检查：replaces 必须指向同组内真实存在的 job。
    by_id = {entry.job_id: entry for entry in chain_entries}
    for entry in chain_entries:
        if entry.replaces is not None and entry.replaces not in by_id:
            warnings.append(
                f"{platform}/{logical_run} 的 job {entry.job_id} 声明替代 job {entry.replaces}，"
                "但索引中没有同一逻辑运行的该记录，替代链可能断裂"
            )

    head_record = executions.get(head_job_id)
    last_complete_job_id: Optional[int] = None
    for entry in reversed(chain_entries):
        record = executions.get(entry.job_id)
        if record is not None and record.complete:
            last_complete_job_id = entry.job_id
            break

    if head_record is None:
        return LogicalRunReport(
            platform=platform,
            logical_run=logical_run,
            state=STATE_NO_ARTIFACTS,
            head_job_id=head_job_id,
            chain_job_ids=chain_job_ids,
            last_complete_job_id=last_complete_job_id,
            reason=f"索引已登记当前执行 job {head_job_id}，但尚未收到其制品明细",
        )

    if not head_record.complete:
        missing = ""
        if head_entry.expected_parts:
            present = set(head_record.present_parts)
            missing_parts = [
                part for part in head_entry.expected_parts if part not in present
            ]
            if missing_parts:
                missing = f"，缺少制品部分: {', '.join(missing_parts)}"
        return LogicalRunReport(
            platform=platform,
            logical_run=logical_run,
            state=STATE_AWAITING_COMPLETION,
            head_job_id=head_job_id,
            chain_job_ids=chain_job_ids,
            last_complete_job_id=last_complete_job_id,
            reason=f"当前替代执行 job {head_job_id} 状态为 {head_record.job_status or '未知'}，"
            f"但制品尚未齐件（版本 {head_record.version}）{missing}；新执行未齐前不计入平台，"
            "旧执行仅保留在历史中",
        )

    counts = head_record.counts()
    adopted = AdoptedExecution(
        job_id=head_job_id,
        platform=platform,
        logical_run=logical_run,
        version=head_record.version,
        complete=True,
        job_status=head_record.job_status,
        counts=counts,
        suite_names=[suite.name for suite in head_record.suites],
    )
    return LogicalRunReport(
        platform=platform,
        logical_run=logical_run,
        state=STATE_ADOPTED,
        head_job_id=head_job_id,
        chain_job_ids=chain_job_ids,
        adopted=adopted,
        last_complete_job_id=last_complete_job_id,
        reason=f"采纳当前齐件执行 job {head_job_id}（版本 {head_record.version}）",
    )


def _build_platform_column(
    platform: str, runs: list[LogicalRunReport]
) -> PlatformColumn:
    counts = CaseCounts()
    adopted_job_ids: list[int] = []
    has_pending_run = False
    has_failed_adoption = False

    for run in runs:
        if run.adopted is not None:
            counts.merge(run.adopted.counts)
            adopted_job_ids.append(run.adopted.job_id)
            if run.adopted.counts.verdict == PLATFORM_FAILED:
                has_failed_adoption = True
        elif run.state in (
            STATE_AWAITING_COMPLETION,
            STATE_NO_ARTIFACTS,
            STATE_CHAIN_CONFLICT,
        ):
            has_pending_run = True

    if has_failed_adoption:
        state = PLATFORM_FAILED
    elif runs and all(run.adopted is not None for run in runs):
        state = PLATFORM_PASSED if counts.verdict == PLATFORM_PASSED else counts.verdict
    elif has_pending_run:
        state = PLATFORM_PENDING
    else:
        state = PLATFORM_EMPTY

    return PlatformColumn(
        platform=platform,
        state=state,
        counts=counts,
        runs=runs,
        adopted_job_ids=adopted_job_ids,
    )


def _compute_dispositions(
    columns: dict[str, PlatformColumn],
    executions: dict[int, ExecutionRecord],
) -> dict[int, str]:
    dispositions: dict[int, str] = {}
    adopted_by_job = {
        job_id for column in columns.values() for job_id in column.adopted_job_ids
    }

    for column in columns.values():
        for run in column.runs:
            chain_ids = run.chain_job_ids
            head_id = run.head_job_id
            for job_id in chain_ids:
                record = executions.get(job_id)
                if job_id in adopted_by_job:
                    dispositions[job_id] = DISPOSITION_ADOPTED
                elif job_id == head_id and record is not None and not record.complete:
                    dispositions[job_id] = DISPOSITION_HEAD_INCOMPLETE
                elif job_id == head_id and record is None:
                    dispositions[job_id] = DISPOSITION_HEAD_INCOMPLETE
                else:
                    dispositions[job_id] = DISPOSITION_SUPERSEDED
    for job_id in executions:
        dispositions.setdefault(job_id, DISPOSITION_UNINDEXED)
    return dispositions


def _reconcile_summary(
    report: DailyReport,
    summaries: list[SummarySnapshot],
) -> Optional[ReconciliationCheck]:
    """把平台采纳结果与最新一份摘要按 build_ids 核对。

    摘要口径独立：这里只产出核对结论，不修改任何摘要或平台数字。
    """
    if not summaries:
        return None
    latest = summaries[-1]
    summary_suites = latest.suites()
    build_to_suites: dict[int, list[dict[str, Any]]] = defaultdict(list)
    summary_build_ids: list[int] = []
    for suite in summary_suites:
        for build_id in suite.get("build_ids") or []:
            try:
                build_id_int = int(build_id)
            except (TypeError, ValueError):
                continue
            build_to_suites[build_id_int].append(suite)
            if build_id_int not in summary_build_ids:
                summary_build_ids.append(build_id_int)

    adopted_jobs = sorted(
        {
            job_id
            for column in report.platforms.values()
            for job_id in column.adopted_job_ids
        }
    )
    items: list[dict[str, Any]] = []
    notes: list[str] = []
    all_match = True

    for column in report.platforms.values():
        for run in column.runs:
            if run.adopted is None:
                continue
            job_id = run.adopted.job_id
            related = build_to_suites.get(job_id, [])
            detail_failed = run.adopted.counts.failed + run.adopted.counts.error
            if not related:
                items.append(
                    {
                        "platform": column.platform,
                        "logical_run": run.logical_run,
                        "job_id": job_id,
                        "summary_suites": [],
                        "summary_failed": None,
                        "detail_failed": detail_failed,
                        "matches": None,
                        "note": "最新摘要的 build_ids 未包含该采纳 job，摘要可能是更早时点的快照",
                    }
                )
                notes.append(
                    f"平台 {column.platform} 采纳 job {job_id}，但摘要 #{latest.sequence} 的 build_ids "
                    f"{sorted(build_to_suites)} 中没有它（摘要保留自己的发布时点口径）"
                )
                all_match = False
                continue
            summary_failed = sum(
                int(suite.get("failed_count") or 0) + int(suite.get("error_count") or 0)
                for suite in related
            )
            # 口径不同（摘要按其上传报告统计），失败数完全相等仅作强核对；
            # 对齐只要求通过/失败方向一致。
            direction_matches = (summary_failed == 0) == (detail_failed == 0)
            items.append(
                {
                    "platform": column.platform,
                    "logical_run": run.logical_run,
                    "job_id": job_id,
                    "summary_suites": [suite.get("name") for suite in related],
                    "summary_failed": summary_failed,
                    "detail_failed": detail_failed,
                    "matches": direction_matches,
                    "strict_counts_match": summary_failed == detail_failed,
                }
            )
            if not direction_matches:
                all_match = False
                notes.append(
                    f"job {job_id} 平台明细结论与摘要不一致: 摘要失败/错误 {summary_failed}，"
                    f"采纳明细失败/错误 {detail_failed}"
                )

    # 摘要中出现、但当前平台没有采纳的 build（典型：被替代的旧 job 快照）。
    adopted_set = set(adopted_jobs)
    for build_id in sorted(set(summary_build_ids) - adopted_set):
        related = build_to_suites.get(build_id, [])
        failed = sum(
            int(suite.get("failed_count") or 0) + int(suite.get("error_count") or 0)
            for suite in related
        )
        items.append(
            {
                "platform": None,
                "logical_run": None,
                "job_id": build_id,
                "summary_suites": [suite.get("name") for suite in related],
                "summary_failed": failed,
                "detail_failed": None,
                "matches": None,
                "note": "该 build 属于摘要时点的执行；当前平台栏未采纳它（已被替代或尚未齐件）",
            }
        )
        notes.append(
            f"摘要 #{latest.sequence} 含 build job {build_id}，当前平台栏未采纳该执行"
        )

    # 对齐判定：采纳 job 集合与最新摘要 build_ids 集合完全对应，
    # 且每个重叠 job 的通过/失败方向一致。集合不一致通常意味着摘要仍是
    # 更早时点的快照（如替代发生、新执行未齐），只提示差异，不回改摘要。
    summary_set = set(summary_build_ids)
    set_correspondence = adopted_set == summary_set
    direction_ok = all(
        item.get("matches") is not False
        for item in items
        if item.get("job_id") in adopted_set and item.get("job_id") in summary_set
    )
    aligned = set_correspondence and direction_ok and all_match

    passing_summary_builds = [
        build_id
        for build_id in summary_build_ids
        if all(
            int(suite.get("failed_count") or 0) + int(suite.get("error_count") or 0)
            == 0
            for suite in build_to_suites.get(build_id, [])
        )
    ]
    passing_adopted = [
        run.adopted.job_id
        for column in report.platforms.values()
        for run in column.runs
        if run.adopted is not None and run.adopted.counts.verdict == PLATFORM_PASSED
    ]
    if sorted(passing_summary_builds) != sorted(passing_adopted):
        notes.append(
            f"通过执行集合不一致: 摘要口径 {sorted(passing_summary_builds)}，平台采纳口径 {sorted(passing_adopted)}"
        )

    return ReconciliationCheck(
        aligned=aligned,
        summary_sequence=latest.sequence,
        items=items,
        adopted_job_ids=adopted_jobs,
        summary_build_ids=summary_build_ids,
        notes=notes,
    )


def build_daily_report(
    store: ReportStore,
    *,
    pipeline_id: Optional[str] = None,
    generated_at: Optional[str] = None,
    reconcile: bool = True,
) -> DailyReport:
    """根据存储当前状态构建测试日报。"""
    warnings = list(store.warnings)
    pending = list(store.pending)
    _attach_name_candidates(pending, store.executions)

    index_groups = store.index.runs()
    columns: dict[str, PlatformColumn] = {}
    for (platform_raw, logical_run), group_entries in index_groups.items():
        platform = normalize_platform(platform_raw)
        chain = store.index.chain(group_entries)
        run_report = _build_run_report(
            platform, logical_run, chain, store.executions, warnings
        )
        columns.setdefault(
            platform,
            PlatformColumn(
                platform=platform, state=PLATFORM_EMPTY, counts=CaseCounts()
            ),
        )
        columns[platform].runs.append(run_report)

    # 汇总每个平台列。
    final_columns: dict[str, PlatformColumn] = {}
    for platform, column in columns.items():
        final_columns[platform] = _build_platform_column(platform, column.runs)

    dispositions = _compute_dispositions(final_columns, store.executions)

    report = DailyReport(
        pipeline_id=str(pipeline_id) if pipeline_id is not None else None,
        generated_at=generated_at or _now_iso(),
        summary_snapshots=list(store.summaries),
        platforms=final_columns,
        executions=[store.executions[job_id] for job_id in sorted(store.executions)],
        dispositions=dispositions,
        pending=pending,
        warnings=sorted(set(warnings)),
    )
    if reconcile:
        report.reconciliation = _reconcile_summary(report, store.summaries)
    return report
