#!/usr/bin/env python3
"""值班维修周报样件的端到端流水线与自检入口。

运行（仓库根目录）：

    .venv/bin/python build_weekly_report.py

产出（均在 ``output/``）：

- ``weekly_maintenance_W49_v1_initial.xlsx``：首次发布版（题面样件口径）；
- ``weekly_maintenance_W49_v2_corrected.xlsx``：补签改期后的更正版；
- ``store/partitions/*.json``、``store/weeks/*.json``：日期分区与周滚动表；
- ``release_ledger.json``：只追加发布台账；
- ``verification_report.json`` / ``verification_report.md``：全部验收检查结果；
- ``openpyxl_reopen/``：独立读取器另存回环产物。

流水线在内存中先构造 v1 样件并写出 v1 工作簿与台账，再把 v1 分区落盘，
通过带访问审计的补签服务执行 B 的改期（只读取两个受影响日分区和 W49
周滚动表），然后生成 v2，最后用独立 XML 复核器与 openpyxl 交叉检查。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from weekly_report import seed  # noqa: E402
from weekly_report.ledger import ReleaseLedger  # noqa: E402
from weekly_report.model import compute_week_stats, week_date_range  # noqa: E402
from weekly_report.store import DateCorrectionSignoff, PartitionStore  # noqa: E402
from weekly_report.workbook_builder import build_workbook  # noqa: E402
from weekly_report.verifier import check_edition  # noqa: E402

OUTPUT_DIR = ROOT / "output"
V1_FILENAME = "weekly_maintenance_W49_v1_initial.xlsx"
V2_FILENAME = "weekly_maintenance_W49_v2_corrected.xlsx"
EXPECTED_SIGNOFF_ACCESS = [
    "day:2026-11-30",
    "day:2026-12-01",
    "week:2026-W49",
]

DEFINITION_LINES = [
    "数据范围：2026-W49（2026-11-30 周一 至 2026-12-06 周日）值班维修；"
    "每张工单一行，保留工单ID与原件编号。",
    "覆盖 = 取得读数工单数 / 已列计划工单数，分母以“维修明细”登记为准；"
    "未交日报的日期不臆造计划数。",
    "中位耗时：日口径取当天实测耗时中位数，周口径取全周实测耗时池中位数；"
    "偶数样本取中间两值的平均。",
    "耗时 0 是“确实报零”的实测值，折线画在 0；单元格留空表示未取得读数"
    "或当天根本没交日报，折线按缺口处理。",
    "同一分钟的 A（耗时 0）与 B（耗时 4）是两张独立维修单，明细分行、"
    "原件编号不同，任何汇总都不得合并。",
]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def day_summary(week_stats) -> list[dict[str, Any]]:
    return [
        {
            "day": row.day,
            "submission": row.submission,
            "planned": row.planned,
            "measured": row.measured,
            "coverage": row.coverage_text,
            "median": row.median,
            "chart_value": row.chart_value,
            "durations": row.durations,
            "zero_count": row.zero_count,
            "no_reading_count": row.no_reading_count,
        }
        for row in week_stats.day_stats
    ]


def v1_check_rows(v1_stats) -> list[tuple[str, str, str, str]]:
    d1 = next(row for row in v1_stats.day_stats if row.day == seed.SAMPLE_DAY)
    return [
        (
            "样件日覆盖（2026-11-30）",
            "2/3：A=0、B=4 有读数，C 计划无读数",
            f"{d1.coverage_text}（计划 {d1.planned}、读数 {d1.measured}）",
            "维修明细 6 行内的 A/B/C；日统计 11-30 行",
        ),
        (
            "样件日中位耗时",
            "2（实测集合 {0, 4} 的中位数）",
            f"{d1.median}",
            "日统计!I4 与图表源 M4；复核公式 sheet",
        ),
        (
            "同分钟两张维修单",
            "A 耗时 0、B 耗时 4，各自独立",
            "A=0 与 B=4 为两行，工单/原件编号均不同",
            "维修明细 工单 WX-20261130-001/002，同分钟键 2026-11-30 09:00",
        ),
        (
            "真零 vs 未交空缺",
            "实报零画 0 点；未交日报画缺口",
            "A 的耗时单元格为数值 0；2026-12-02 未交日报、图表源 M6 留空",
            "维修明细!I3；日统计 12-02 行；趋势图 dispBlanksAs=gap",
        ),
        (
            "周口径 W49",
            "覆盖与中位在周范围可复核",
            f"{v1_stats.coverage_text}；周中位 {v1_stats.median}"
            f"（实测池 {v1_stats.durations}）",
            "周统计 2026-W49 行；复核公式 sheet",
        ),
        (
            "发布版本",
            "v1 首次发布并保留原记录",
            seed.PUBLISH_ID_V1,
            "发布记录 sheet；output/release_ledger.json",
        ),
    ]


def v2_check_rows(v2_stats, signoff_result) -> list[tuple[str, str, str, str]]:
    d1 = next(row for row in v2_stats.day_stats if row.day == seed.SAMPLE_DAY)
    d2 = next(row for row in v2_stats.day_stats if row.day == seed.NEXT_DAY)
    return [
        (
            "日报补签改期",
            "B 获准改到下一天 2026-12-01",
            f"{seed.SIGNOFF_ID} 已执行；B 服务日期改为 {seed.NEXT_DAY}，"
            "保留原工单与原件号",
            "维修明细 B 行“更正/补签记录”列；output/store 访问审计",
        ),
        (
            "第一天改为真零",
            "11-30 仅剩 A=0 与无读数 C",
            f"覆盖 {d1.coverage_text}；中位 {d1.median}；折线缓存 idx=0 为 0 点",
            "日统计 11-30 行；趋势图 chart cache",
        ),
        (
            "下一天汇总",
            "次日原有实测 10，并入改期 B=4",
            f"覆盖 {d2.coverage_text}；中位 {d2.median}（{d2.durations}）",
            "日统计 12-01 行；维修明细 E/B 两行",
        ),
        (
            "新版两天不同原件",
            "两天能查到不同的原件",
            "11-30：YJ-20261130-A、YJ-PLAN-20261130-C；"
            "12-01：YJ-20261201-E、YJ-20261130-B",
            "维修明细“原件编号”列按服务日期筛选",
        ),
        (
            "周口径保持可复核",
            "改期只在日之间重分布",
            f"W49 仍为 {v2_stats.coverage_text}、周中位 {v2_stats.median}",
            "周统计 2026-W49 行；复核公式 sheet",
        ),
        (
            "补签读取范围",
            "只涉及受影响的日、周，不读无关日期",
            f"访问键 {signoff_result.accessed_keys}",
            "verification_report.json: signoff.accessed_keys",
        ),
        (
            "发布台账与旧文件",
            "旧文件保持原发布记录；一次更正重发不多算",
            f"台账口径：首次发布 1、更正 {seed.CORRECTION_ID} 计 1 次、重发仅留痕；"
            "v1 文件写出后不再被改写",
            "发布记录 sheet（v1 仅首条；v2 含更正）；release_ledger.json",
        ),
    ]


def _release_row(
    record_id: str,
    event: str,
    linked: str,
    edition: str,
    filename: str,
    at: str,
    detail: str,
) -> dict[str, str]:
    return {
        "record_id": record_id,
        "event": event,
        "linked": linked,
        "edition": edition,
        "filename": filename,
        "at": at,
        "detail": detail,
    }


def display_path(path: Path) -> str:
    """仓库内路径显示为相对路径，仓库外（如测试临时目录）用绝对路径。"""
    try:
        return str(path.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        return str(path)


def run_openpyxl_crosscheck(v1_path: Path, v2_path: Path) -> dict[str, Any]:
    script = ROOT / "weekly_report" / "openpyxl_crosscheck.py"
    python_bin = shutil.which("python3") or shutil.which("python") or sys.executable
    try:
        completed = subprocess.run(
            [python_bin, str(script), str(v1_path), str(v2_path)],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "error", "python": python_bin, "error": repr(exc)}

    result: dict[str, Any] = {
        "status": "ran",
        "python": python_bin,
        "returncode": completed.returncode,
        "stderr_tail": completed.stderr[-800:],
    }
    try:
        result["report"] = json.loads(completed.stdout)
    except json.JSONDecodeError:
        result["stdout_tail"] = completed.stdout[-1200:]
    if completed.returncode == 3:
        result["status"] = "skipped"
    elif completed.returncode == 0 and "report" in result:
        result["status"] = "passed"
    else:
        result["status"] = "failed"
    return result


def write_markdown_report(report: dict[str, Any], path: Path) -> None:
    lines: list[str] = []
    lines.append("# 值班维修周报复核报告（GSB1109-PERSONAL-62971）")
    lines.append("")
    lines.append(f"- 流水线运行时间（样件时钟）：{report['run_clock']}")
    lines.append(
        f"- 总判定：**{'全部通过' if report['all_passed'] else '存在失败项'}**"
    )
    lines.append("")
    lines.append("## 产物")
    for key, value in report["artifacts"].items():
        lines.append(f"- `{key}`: `{value}`")
    lines.append("")
    lines.append("## 样件口径")
    lines.append("")
    lines.append("| 版本 | 样件日覆盖 | 样件日中位 | W49 覆盖 | W49 周中位 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for edition, stats in report["stats"].items():
        d1 = next(row for row in stats["days"] if row["day"] == seed.SAMPLE_DAY)
        lines.append(
            f"| {edition} | {d1['coverage']} | {d1['median']} | "
            f"{stats['coverage_text']} | {stats['median']} |"
        )
    lines.append("")
    lines.append("## 补签访问审计")
    signoff = report["signoff"]
    lines.append(
        f"- 补签单号：`{signoff['signoff_id']}`；工单：`{signoff['ticket_id']}`"
    )
    lines.append(
        f"- 改期：{signoff['from_date']} → {signoff['to_date']}（{signoff['week_id']}）"
    )
    lines.append(f"- 实际读取键：`{signoff['accessed_keys']}`")
    lines.append(f"- 与预期一致：{report['signoff_access_exact']}")
    lines.append("")
    lines.append("## 发布台账")
    summary = report["ledger_summary"]
    lines.append(
        f"- 首次发布 {summary['publish_count']} 条；"
        f"更正 {summary['correction_count']} 条；"
        f"重发留痕 {summary['resend_count']} 条；"
        f"台账条目合计 {summary['entry_count']}。"
    )
    lines.append(
        f"- v1 文件发布后与流水线结束时哈希一致：{report['v1_file_unchanged']}"
    )
    added = report["idempotent_correction_reregister"]["added_entries"]
    lines.append(f"- 重复登记同一更正未新增条目：{added} 条新增")
    lines.append("")
    lines.append("## 独立检查（解包 XML + 图表缓存比对）")
    lines.append("")
    lines.append("| 结果 | 检查项 | 明细 |")
    lines.append("| --- | --- | --- |")
    for check in report["checks"]:
        mark = "PASS" if check["ok"] else "FAIL"
        detail = (check.get("detail") or "").replace("|", "\\|")
        if len(detail) > 220:
            detail = detail[:220] + "…"
        lines.append(f"| {mark} | {check['name']} | {detail} |")
    lines.append("")
    cross = report.get("openpyxl_crosscheck", {})
    lines.append("## openpyxl 独立打开/另存回环")
    lines.append(
        f"- 状态：`{cross.get('status')}`；Python：`{cross.get('python')}`；"
        f"退出码：{cross.get('returncode')}"
    )
    if cross.get("report", {}).get("errors"):
        for error in cross["report"]["errors"]:
            lines.append(f"- ERROR: {error}")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def run_pipeline(output_dir: str | Path = OUTPUT_DIR) -> dict[str, Any]:
    output_dir = Path(output_dir)
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True)

    # 1) v1 样件内存台账与统计
    partitions_v1 = seed.build_seed_partitions()
    rollups_v1 = seed.build_seed_rollups(partitions_v1)
    store = PartitionStore()
    for partition in partitions_v1:
        store.seed_day(partition)
    for rollup in rollups_v1.values():
        store.seed_week_rollup(rollup)

    week_monday, week_sunday = week_date_range(seed.SAMPLE_WEEK)
    sample_week_partitions_v1 = [
        p for p in partitions_v1 if week_monday <= p.day <= week_sunday
    ]
    stats_v1 = compute_week_stats(seed.SAMPLE_WEEK, partitions_v1)
    prior_stats = compute_week_stats(seed.PRIOR_WEEK, partitions_v1)

    v1_path = output_dir / V1_FILENAME
    v1_release_row = _release_row(
        seed.PUBLISH_ID_V1,
        "首次发布",
        "—",
        "v1",
        V1_FILENAME,
        seed.BUILD_TIME_V1,
        "周报首次发布；样件日 2026-11-30 覆盖 2/3、中位 2",
    )
    build_workbook(
        v1_path,
        week_id=seed.SAMPLE_WEEK,
        edition_label="v1 首次发布（题面样件口径）",
        edition_title="值班维修周报 2026-W49（v1 首次发布）",
        generated_at=seed.BUILD_TIME_V1,
        week_partitions=sample_week_partitions_v1,
        week_stats=stats_v1,
        prior_week_stats=prior_stats,
        release_rows=[v1_release_row],
        check_rows=v1_check_rows(stats_v1),
        definition_lines=DEFINITION_LINES,
    )
    v1_sha = sha256_file(v1_path)

    # 2) 只追加台账：登记首次发布
    ledger = ReleaseLedger(output_dir / "release_ledger.json")
    ledger.register_publish(
        release_id=seed.PUBLISH_ID_V1,
        week_id=seed.SAMPLE_WEEK,
        edition="v1",
        filename=V1_FILENAME,
        sha256=v1_sha,
        created_at=seed.BUILD_TIME_V1,
        summary={
            "sample_day": seed.SAMPLE_DAY,
            "sample_coverage": "2/3",
            "sample_median": 2,
            "week_coverage": stats_v1.coverage_text,
            "week_median": stats_v1.median,
        },
        note="周报首次发布；旧文件此后保持原发布记录",
    )

    # 3) v1 分区落盘，补签服务以文件分区模式只读取受影响日/周
    store_dir = output_dir / "store"
    file_store = PartitionStore(store_dir)
    for partition in partitions_v1:
        file_store.seed_day(partition)
    for rollup in rollups_v1.values():
        file_store.seed_week_rollup(rollup)
    file_store.persist()

    signoff_service = DateCorrectionSignoff(file_store)
    signoff_result = signoff_service.move_ticket(
        ticket_id="WX-20261130-002",
        from_date=seed.SAMPLE_DAY,
        to_date=seed.NEXT_DAY,
        signoff_id=seed.SIGNOFF_ID,
        approved_at=seed.SIGNOFF_APPROVED_AT,
        reason=seed.SIGNOFF_REASON,
    )
    signoff_access_exact = signoff_result.accessed_keys == EXPECTED_SIGNOFF_ACCESS

    # 4) 从更正后的分区编译 v2
    corrected_partitions = file_store.load_all_days()
    sample_week_partitions_v2 = [
        p for p in corrected_partitions if week_monday <= p.day <= week_sunday
    ]
    stats_v2 = compute_week_stats(seed.SAMPLE_WEEK, corrected_partitions)

    v2_path = output_dir / V2_FILENAME
    v2_correction_row = _release_row(
        seed.CORRECTION_ID,
        "更正补签重发",
        seed.PUBLISH_ID_V1,
        "v2",
        V2_FILENAME,
        seed.BUILD_TIME_V2,
        f"{seed.SIGNOFF_ID}：B 由 {seed.SAMPLE_DAY} 改至 {seed.NEXT_DAY}",
    )
    build_workbook(
        v2_path,
        week_id=seed.SAMPLE_WEEK,
        edition_label="v2 更正版（补签改期：B 11-30 → 12-01）",
        edition_title="值班维修周报 2026-W49（v2 更正重发）",
        generated_at=seed.BUILD_TIME_V2,
        week_partitions=sample_week_partitions_v2,
        week_stats=stats_v2,
        prior_week_stats=prior_stats,
        release_rows=[v1_release_row, v2_correction_row],
        check_rows=v2_check_rows(stats_v2, signoff_result),
        definition_lines=DEFINITION_LINES,
    )
    v2_sha = sha256_file(v2_path)

    correction_entry = ledger.register_correction(
        correction_id=seed.CORRECTION_ID,
        corrects_release_id=seed.PUBLISH_ID_V1,
        signoff_id=seed.SIGNOFF_ID,
        week_id=seed.SAMPLE_WEEK,
        edition="v2",
        filename=V2_FILENAME,
        sha256=v2_sha,
        created_at=seed.BUILD_TIME_V2,
        summary={
            "sample_day_after": seed.SAMPLE_DAY,
            "sample_day_coverage": "1/2",
            "sample_day_median": 0,
            "next_day": seed.NEXT_DAY,
            "next_day_coverage": "2/2",
            "next_day_median": 7,
            "week_coverage": stats_v2.coverage_text,
            "week_median": stats_v2.median,
        },
        reason=seed.SIGNOFF_REASON,
    )

    # 5) 幂等重登记 + 一次重发留痕
    entries_before_reregister = len(ledger.entries)
    duplicate_entry = ledger.register_correction(
        correction_id=seed.CORRECTION_ID,
        corrects_release_id=seed.PUBLISH_ID_V1,
        signoff_id=seed.SIGNOFF_ID,
        week_id=seed.SAMPLE_WEEK,
        edition="v2",
        filename=V2_FILENAME,
        sha256=v2_sha,
        created_at=seed.BUILD_TIME_V2,
        summary={},
        reason=seed.SIGNOFF_REASON,
    )
    entries_after_reregister = len(ledger.entries)
    idempotent_ok = (
        duplicate_entry is correction_entry
        and entries_before_reregister == entries_after_reregister
    )

    ledger.record_resend(
        correction_id=seed.CORRECTION_ID,
        at=seed.LEDGER_TIME_RESEND,
        channel="值班周报分发群",
        note="更正版重新发送；同一更正不重复计数",
    )
    ledger_summary = ledger.summary()

    # 6) 旧文件保持原记录：v1 文件此后从未被写，哈希应与台账一致
    v1_sha_at_end = sha256_file(v1_path)
    v1_unchanged = v1_sha_at_end == v1_sha == ledger.entries[0]["sha256"]

    # 7) 独立 XML 复核
    _, v1_checks = check_edition(v1_path, "v1")
    _, v2_checks = check_edition(v2_path, "v2")
    all_checks = [check.to_dict() for check in (*v1_checks, *v2_checks)]

    # 8) openpyxl 交叉读取与另存回环
    crosscheck = run_openpyxl_crosscheck(v1_path, v2_path)
    cross_errors = (
        crosscheck.get("report", {}).get("errors", [])
        if crosscheck.get("status") == "passed"
        else []
    )
    cross_ok = crosscheck.get("status") in ("passed", "skipped") and not cross_errors

    pipeline_invariants = {
        "signoff_access_exact": signoff_access_exact,
        "v1_file_unchanged": v1_unchanged,
        "idempotent_correction_reregister": {
            "ok": idempotent_ok,
            "added_entries": entries_after_reregister - entries_before_reregister,
        },
        "ledger_counts": {
            "publish_count": ledger_summary.publish_count == 1,
            "correction_count": ledger_summary.correction_count == 1,
            "resend_count": ledger_summary.resend_count == 1,
        },
    }

    checks_passed = all(check["ok"] for check in all_checks)
    all_passed = (
        checks_passed
        and signoff_access_exact
        and v1_unchanged
        and idempotent_ok
        and all(pipeline_invariants["ledger_counts"].values())
        and cross_ok
    )

    report: dict[str, Any] = {
        "task": "GSB1109-PERSONAL-62971",
        "run_clock": seed.BUILD_TIME_V2,
        "all_passed": all_passed,
        "artifacts": {
            "v1_workbook": display_path(v1_path),
            "v2_workbook": display_path(v2_path),
            "ledger": display_path(output_dir / "release_ledger.json"),
            "store_dir": display_path(store_dir),
            "verification_json": display_path(output_dir / "verification_report.json"),
            "verification_markdown": display_path(
                output_dir / "verification_report.md"
            ),
        },
        "stats": {
            "v1": {
                "week_id": stats_v1.week_id,
                "planned": stats_v1.planned,
                "measured": stats_v1.measured,
                "coverage_text": stats_v1.coverage_text,
                "median": stats_v1.median,
                "days": day_summary(stats_v1),
            },
            "v2": {
                "week_id": stats_v2.week_id,
                "planned": stats_v2.planned,
                "measured": stats_v2.measured,
                "coverage_text": stats_v2.coverage_text,
                "median": stats_v2.median,
                "days": day_summary(stats_v2),
            },
        },
        "signoff": signoff_result.to_dict(),
        "signoff_access_exact": signoff_access_exact,
        "ledger_summary": ledger_summary.to_dict(),
        "ledger_entries": ledger.entries,
        "v1_file_unchanged": v1_unchanged,
        "v1_sha256": v1_sha,
        "v1_sha256_at_end": v1_sha_at_end,
        "idempotent_correction_reregister": pipeline_invariants[
            "idempotent_correction_reregister"
        ],
        "pipeline_invariants": pipeline_invariants,
        "checks": all_checks,
        "openpyxl_crosscheck": crosscheck,
    }

    (output_dir / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_markdown_report(report, output_dir / "verification_report.md")
    return report


def main() -> int:
    report = run_pipeline(OUTPUT_DIR)
    failed = [check for check in report["checks"] if not check["ok"]]
    print("=" * 72)
    passed_count = len(report["checks"]) - len(failed)
    print(f"v1/v2 XML 复核：{passed_count}/{len(report['checks'])} 项通过")
    for check in report["checks"]:
        if not check["ok"]:
            print(f"  [FAIL] {check['name']} — {check['detail']}")
    print(
        f"补签访问审计：{report['signoff']['accessed_keys']} "
        f"exact={report['signoff_access_exact']}"
    )
    print(f"台账：{report['ledger_summary']}")
    print(f"v1 文件哈希不变：{report['v1_file_unchanged']}")
    print(f"openpyxl 交叉检查：{report['openpyxl_crosscheck'].get('status')}")
    print(f"总判定：{'全部通过' if report['all_passed'] else '存在失败'}")
    print(f"报告：{OUTPUT_DIR / 'verification_report.md'}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
