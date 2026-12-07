"""把 :class:`~test_daily_report.model.DailyReport` 渲染为测试日报 Markdown。"""

from __future__ import annotations

import json
from typing import Any, Optional

from .model import CaseCounts, DailyReport, LogicalRunReport, PlatformColumn


def report_to_dict(report: DailyReport) -> dict[str, Any]:
    return report.to_dict()


def render_json(
    report: DailyReport, *, indent: int = 2, ensure_ascii: bool = False
) -> str:
    return json.dumps(
        report.to_dict(), indent=indent, ensure_ascii=ensure_ascii, default=str
    )


def _escape_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _verdict_label(state: str) -> str:
    return {
        "passed": "✅ 通过",
        "failed": "❌ 失败",
        "pending": "⏳ 待齐/待采纳",
        "empty": "— 无明细",
        "adopted": "✅ 已采纳",
        "awaiting_completion": "⏳ 新执行未齐",
        "no_artifacts": "⏳ 尚无制品",
        "chain_conflict": "⚠️ 替代链异常",
    }.get(state, state)


def _disposition_label(disposition: str) -> str:
    return {
        "adopted": "当前采纳",
        "head_incomplete": "当前头部·制品未齐",
        "superseded_history": "已被替代·留档历史",
        "unindexed": "索引外",
    }.get(disposition, disposition)


def _render_summary_section(report: DailyReport) -> list[str]:
    lines = [
        "## 一、流水线测试摘要（`test_report_summary` 原口径）",
        "",
        "> 摘要为 GitLab 按发布时点生成的快照，本日报原样保留其口径，"
        "不随明细对账重算；摘要可先于明细核对发布。",
        "",
    ]
    if not report.summary_snapshots:
        lines.append("暂无 `test_report_summary` 快照。")
        lines.append("")
        return lines

    for snapshot in report.summary_snapshots:
        total = snapshot.total()
        published = (
            f"，发布时间 {snapshot.published_at}" if snapshot.published_at else ""
        )
        lines.append(f"### 摘要快照 #{snapshot.sequence}{published}")
        lines.append("")
        lines.append(
            f"- 总计 **{total['count'] if total['count'] is not None else '?'}** 条用例："
            f"通过 {total['success'] if total['success'] is not None else '?'}，"
            f"失败 {total['failed'] if total['failed'] is not None else '?'}，"
            f"跳过 {total['skipped'] if total['skipped'] is not None else '?'}，"
            f"错误 {total['error'] if total['error'] is not None else '?'}"
            + (f"，套件错误 {total['suite_error']}" if total.get("suite_error") else "")
        )
        lines.append("")
        lines.append("| 套件 | build_ids（job） | 总数 | 通过 | 失败 | 跳过 | 错误 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for suite in snapshot.suites():
            build_ids = (
                ", ".join(str(build_id) for build_id in suite.get("build_ids") or [])
                or "—"
            )
            lines.append(
                "| {name} | {builds} | {total} | {success} | {failed} | {skipped} | {error} |".format(
                    name=_escape_cell(suite.get("name")),
                    builds=_escape_cell(build_ids),
                    total=suite.get("total_count") or suite.get("count") or 0,
                    success=suite.get("success_count") or suite.get("success") or 0,
                    failed=suite.get("failed_count") or suite.get("failed") or 0,
                    skipped=suite.get("skipped_count") or suite.get("skipped") or 0,
                    error=suite.get("error_count") or suite.get("error") or 0,
                )
            )
        lines.append("")
    return lines


def _render_platform_section(report: DailyReport) -> list[str]:
    lines = [
        "## 二、平台栏（按制品索引归因，采纳各逻辑运行当前齐件执行）",
        "",
        "> 只有明确归到某次 job 执行、且该执行制品齐件的明细才计入平台；"
        "替代链头部未齐时该逻辑运行标记待齐，旧执行只进入历史。",
        "",
    ]
    if not report.platforms:
        lines.append("暂无平台归因数据。")
        lines.append("")
        return lines

    lines.append(
        "| 平台 | 逻辑运行 | 采纳 Job | 版本 | Job 状态 | 用例(总/过/败/跳/错) | 结论 | 说明 |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for column in sorted(report.platforms.values(), key=lambda item: item.platform):
        for run in run_rows(column):
            if run.adopted is not None:
                counts = run.adopted.counts
                adopted = (
                    f"job {run.adopted.job_id}"
                    if run.adopted.job_id == run.head_job_id
                    else f"job {run.adopted.job_id}（头部 {run.head_job_id}）"
                )
                version = run.adopted.version
                job_status = run.adopted.job_status or "—"
                verdict = _verdict_label(counts.verdict)
                reason = run.reason
            else:
                adopted = (
                    f"—（当前头部 job {run.head_job_id} 未齐）"
                    if run.head_job_id is not None
                    else "—"
                )
                version = "—"
                head_record = next(
                    (e for e in report.executions if e.job_id == run.head_job_id), None
                )
                job_status = head_record.job_status or "—" if head_record else "—"
                counts = CaseCounts()
                verdict = _verdict_label(run.state)
                reason = run.reason
            lines.append(
                "| {platform} | {run_name} | {adopted} | {version} | {job_status} | "
                "{counts} | {verdict} | {reason} |".format(
                    platform=_escape_cell(column.platform),
                    run_name=_escape_cell(run.logical_run),
                    adopted=_escape_cell(adopted),
                    version=_escape_cell(version),
                    job_status=_escape_cell(job_status),
                    counts=f"{counts.total}/{counts.success}/{counts.failed}/{counts.skipped}/{counts.error}",
                    verdict=verdict,
                    reason=_escape_cell(reason),
                )
            )
        platform_counts = column.counts
        lines.append(
            "| **{platform} 合计** | — | {jobs} | — | — | {counts} | **{verdict}** | "
            "仅统计已采纳执行 |".format(
                platform=_escape_cell(column.platform),
                jobs=", ".join(f"job {job_id}" for job_id in column.adopted_job_ids)
                or "无",
                counts=(
                    f"{platform_counts.total}/{platform_counts.success}/"
                    f"{platform_counts.failed}/{platform_counts.skipped}/{platform_counts.error}"
                ),
                verdict=_verdict_label(column.state),
            )
        )
    lines.append("")
    return lines


def run_rows(column: PlatformColumn) -> list[LogicalRunReport]:
    return sorted(column.runs, key=lambda run: run.logical_run)


def _render_history_section(report: DailyReport) -> list[str]:
    lines = [
        "## 三、逻辑运行替代链与执行历史",
        "",
        "| Job | 平台 | 逻辑运行 | 替代 | 版本 | 制品齐件 | Job 状态 | 明细结论 | 用例(过/败/跳/错) | 处置 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    if not report.executions:
        lines.append("| — | — | — | — | — | — | — | — | — | 暂无归档执行 |")
    for execution in sorted(
        report.executions,
        key=lambda item: (item.platform, item.logical_run, item.job_id),
    ):
        counts = execution.counts()
        disposition = report.dispositions.get(execution.job_id, "")
        lines.append(
            "| {job_id} | {platform} | {run} | {replaces} | {version} | {complete} | {job_status} | "
            "{verdict} | {counts} | {disposition} |".format(
                job_id=execution.job_id,
                platform=_escape_cell(execution.platform),
                run=_escape_cell(execution.logical_run),
                replaces=execution.replaces if execution.replaces is not None else "—",
                version=_escape_cell(execution.version),
                complete="是" if execution.complete else "否（半份）",
                job_status=_escape_cell(execution.job_status or "—"),
                verdict=_verdict_label(execution.verdict),
                counts=f"{counts.success}/{counts.failed}/{counts.skipped}/{counts.error}",
                disposition=_disposition_label(disposition),
            )
        )
    lines.append("")
    return lines


def _render_pending_section(report: DailyReport) -> list[str]:
    lines = [
        "## 四、待核明细（无 Job 归属，单独待核，不计入平台）",
        "",
    ]
    if not report.pending:
        lines.append("无待核条目。")
        lines.append("")
        return lines

    lines.append(
        "| 套件名 | 用例名 | 状态 | 类型 | 疑似同名归因（仅提示，不自动采纳） | 原因 |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for item in report.pending:
        candidates = (
            "；".join(
                f"job {candidate['job_id']}({candidate['platform']}/{candidate['logical_run']},"
                f"{candidate['status']},齐件={candidate['complete']})"
                for candidate in item.name_match_candidates
            )
            or "无同名条目"
        )
        lines.append(
            "| {suite} | {case} | {status} | {kind} | {candidates} | {reason} |".format(
                suite=_escape_cell(item.suite_name),
                case=_escape_cell(item.case_name),
                status=_escape_cell(item.status or "—"),
                kind=_escape_cell(item.kind),
                candidates=_escape_cell(candidates),
                reason=_escape_cell(item.reason),
            )
        )
    lines.append("")
    return lines


def _render_reconciliation_section(report: DailyReport) -> list[str]:
    lines = ["## 五、平台栏与最新摘要核对", ""]
    check = report.reconciliation
    if check is None:
        lines.append("尚无摘要快照，无法核对。")
        lines.append("")
        return lines

    lines.append(
        f"最新摘要快照 #{check.summary_sequence}；平台采纳 job："
        f"{', '.join(str(job_id) for job_id in check.adopted_job_ids) or '无'}；"
        f"摘要 build_ids：{', '.join(str(job_id) for job_id in check.summary_build_ids) or '无'}。"
    )
    lines.append("")
    lines.append(
        "核对结论："
        + (
            "✅ 方向一致"
            if check.aligned
            else "⚠️ 存在口径/时点差异（摘要保留自身口径，不回改）"
        )
    )
    lines.append("")
    if check.items:
        lines.append(
            "| 平台 | 逻辑运行 | 采纳/摘要 Job | 摘要套件 | 摘要失败/错误 | 采纳明细失败/错误 | 方向一致 | 备注 |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for item in check.items:
            match = item.get("matches")
            match_label = "—" if match is None else ("一致" if match else "不一致")
            lines.append(
                "| {platform} | {run} | {job} | {suites} | {summary_failed} | {detail_failed} | {match} | {note} |".format(
                    platform=_escape_cell(item.get("platform") or "—"),
                    run=_escape_cell(item.get("logical_run") or "—"),
                    job=item.get("job_id"),
                    suites=_escape_cell(
                        ", ".join(item.get("summary_suites") or []) or "—"
                    ),
                    summary_failed=item.get("summary_failed")
                    if item.get("summary_failed") is not None
                    else "—",
                    detail_failed=item.get("detail_failed")
                    if item.get("detail_failed") is not None
                    else "—",
                    match=match_label,
                    note=_escape_cell(item.get("note") or ""),
                )
            )
        lines.append("")
    for note in check.notes:
        lines.append(f"- {note}")
    if check.notes:
        lines.append("")
    return lines


def _render_warnings(report: DailyReport) -> list[str]:
    if not report.warnings:
        return []
    lines = ["## 六、过程告警", ""]
    for warning in report.warnings:
        lines.append(f"- ⚠️ {warning}")
    lines.append("")
    return lines


def render_markdown(report: DailyReport, *, title: Optional[str] = None) -> str:
    """渲染完整测试日报 Markdown。"""
    pipeline = report.pipeline_id or "未知 pipeline"
    header_title = title or f"GitLab 流水线 {pipeline} 测试日报"
    lines = [
        f"# {header_title}",
        "",
        f"- 生成时间：{report.generated_at}",
        f"- Pipeline：`{pipeline}`",
        "- 口径：平台栏只计明确归因到 job 执行且齐件的明细；无 job 归属条目单独待核；摘要保留 GitLab 原口径。",
        "",
    ]
    lines.extend(_render_summary_section(report))
    lines.extend(_render_platform_section(report))
    lines.extend(_render_history_section(report))
    lines.extend(_render_pending_section(report))
    lines.extend(_render_reconciliation_section(report))
    lines.extend(_render_warnings(report))
    return "\n".join(lines).rstrip() + "\n"
