"""Render the regression report (``report.md``) from audit artifacts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .audit import COLLISIONS_NAME, LEDGER_NAME, SUMMARY_NAME
from .corpus import curated_specs
from .model import STAGE_LABELS_ZH


def _dash(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return str(value)


def _stage_label(code: str | None) -> str:
    if not code:
        return "无丢失"
    return f"{code}（{STAGE_LABELS_ZH.get(code, code)}）"


def _decision_cn(decision: str) -> str:
    return {
        "accepted": "接纳",
        "rejected_out_of_range": "超范围拒收",
        "hold_explicit_null": "挂起·明确空",
        "hold_not_reported": "挂起·未上报",
        "hold_unverified_receipt": "挂起·回条未确证",
    }.get(decision, decision)


def _path_cell(path_result: dict[str, Any]) -> str:
    first = _stage_label(path_result.get("first_loss_stage"))
    final = f"{_dash(path_result.get('final_wire_kind'))}:{_dash(path_result.get('final_token'))}"
    decision = f"{_decision_cn(path_result.get('decision', ''))}"
    flip = "；资格翻转" if path_result.get("eligibility_changed") else ""
    return f"首失环节={first}<br>终点类型/值=`{final}`<br>判定={decision}{flip}"


def _curated_rows(out_dir: Path) -> dict[str, dict[str, Any]]:
    wanted = {item.occurrence_id for item in curated_specs()}
    rows: dict[str, dict[str, Any]] = {}
    with (out_dir / LEDGER_NAME).open("r", encoding="utf-8") as handle:
        for line in handle:
            record = json.loads(line)
            if record["occurrence_id"] in wanted:
                rows[record["occurrence_id"]] = record
    return rows


def render_report(out_dir: str | Path) -> str:
    out_dir = Path(out_dir)
    summary = json.loads((out_dir / SUMMARY_NAME).read_text(encoding="utf-8"))
    collisions = json.loads((out_dir / COLLISIONS_NAME).read_text(encoding="utf-8"))
    curated_rows = _curated_rows(out_dir)
    curated_order = [item.occurrence_id for item in curated_specs()]

    lines: list[str] = []
    lines.append("# 设备测量档案交接 · 精度/类型丢失回归报告")
    lines.append("")
    lines.append("本报告由 `measurement_handoff` 回归引擎生成，对同一份 BSON 测量档案")
    lines.append("分别重放两条交接路径：**普通 JSON**（数值归一化为 binary64）与")
    lines.append("**Canonical Extended JSON**（类型包装、逐值保留）。每条发生记录")
    lines.append("（occurrence）独立成行，记录原始 BSON 类型、各检查点证据、第一次")
    lines.append("丢失精度/类型的环节、可证区间与入库判定。")
    lines.append("")
    lines.append("## 1. 运行总览")
    lines.append("")
    lines.append(f"- 记录总数：**{summary['total_rows']}**")
    lines.append(f"- 结果摘要指纹（与卷数/次序无关）：`{summary['ledger_digest'][:16]}…`")
    lines.append(
        f"- 碰撞组：{summary['collision_group_count']}，其中来源已错的危险组："
        f"**{summary['dangerous_group_count']}**"
    )
    lines.append(f"- 含异常标记的记录：{summary['anomaly_count']}")
    lines.append(
        f"- 追踪内存峰值：{summary['tracemalloc_peak_mib']:.2f} MiB"
        f"（预算 {summary.get('memory_budget_mib')} MiB）；"
        f"进程 RSS 峰值：{summary['rss_max_mib']:.2f} MiB"
    )
    lines.append(f"- 处理卷次序：{', '.join(summary['volume_order']) or '（无卷）'}")
    lines.append("")

    lines.append("## 2. 重点事件逐条核对（固定 SPEC 件）")
    lines.append("")
    lines.append(
        "| 发生 ID | 原始类型 | 原始精确值 | 原始判定 | 普通 JSON 路径 | Canonical EJSON 路径 |"
    )
    lines.append("|---|---|---|---|---|---|")
    for occurrence_id in curated_order:
        row = curated_rows.get(occurrence_id)
        if row is None:
            continue
        plain = row["plain"]
        canonical = row["canonical"]
        lines.append(
            f"| `{occurrence_id}` | `{row['original_kind']}` | `{_dash(row.get('original_token'))}` "
            f"| {_decision_cn(row['original_decision'])} | {_path_cell(plain)} "
            f"| {_path_cell(canonical)} |"
        )
    lines.append("")
    lines.append("> 历史回条件（`SPEC-RECEIPT-*`、`GEN-RCPT-*`）的 `receipt_text` 原文")
    lines.append("> 保存在 ledger 行内，`evidence_verified=false`，判定均为挂起，")
    lines.append("> 不会从显示字符串反推 BSON 数字类型。")
    lines.append("")

    lines.append("## 3. 第一次丢失环节统计")
    lines.append("")
    for path_id, title in (
        ("plain_json", "普通 JSON 路径"),
        ("canonical_ejson", "Canonical EJSON 路径"),
    ):
        lines.append(f"### {title}")
        lines.append("")
        lines.append("| 首失环节 | 条数 |")
        lines.append("|---|---:|")
        counts = summary["first_loss_counts"].get(path_id, {})
        for stage, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| {_stage_label(None if stage == 'preserved' else stage)} | {count} |")
        lines.append("")
        lines.append("| 丢失性质 | 条数 |")
        lines.append("|---|---:|")
        for kind, count in sorted(summary["loss_kind_counts"].get(path_id, {}).items()):
            lines.append(f"| `{kind}` | {count} |")
        lines.append("")
        lines.append(
            f"入库资格相对原始判定发生翻转的记录数：**{summary['eligibility_flips'].get(path_id, 0)}**"
        )
        lines.append("")

    lines.append("## 4. 入库判定分布")
    lines.append("")
    lines.append("| 判定 | 原始 BSON 直入 | 普通 JSON 回灌 | Canonical EJSON 回灌 |")
    lines.append("|---|---:|---:|---:|")
    decision_names = [
        "accepted",
        "rejected_out_of_range",
        "hold_explicit_null",
        "hold_not_reported",
        "hold_unverified_receipt",
    ]
    original_counts: dict[str, int] = {}
    with (out_dir / LEDGER_NAME).open("r", encoding="utf-8") as handle:
        for line in handle:
            record = json.loads(line)
            original_counts[record["original_decision"]] = (
                original_counts.get(record["original_decision"], 0) + 1
            )
    for decision in decision_names:
        lines.append(
            f"| {_decision_cn(decision)} (`{decision}`) | {original_counts.get(decision, 0)} "
            f"| {summary['decision_counts']['plain_json'].get(decision, 0)} "
            f"| {summary['decision_counts']['canonical_ejson'].get(decision, 0)} |"
        )
    lines.append("")

    dangerous = [group for group in collisions["groups"] if group["danger"]]
    informational = [group for group in collisions["groups"] if not group["danger"]]
    lines.append(f"## 5. 终点同值碰撞组（危险 {len(dangerous)} / 保留型 {len(informational)}）")
    lines.append("")
    lines.append("危险组定义：同一路径下终点数值相同，但组内至少一条发生在该路径上已丢失")
    lines.append("类型或精度（即“终点碰巧一致、来源已经错了”）。每组逐条列出发生 ID。")
    lines.append("")
    shown = dangerous[:40]
    for group in shown:
        lines.append(
            f"- **[{group['path']}] 终点键 `{group['endpoint_numeric_key']}`** "
            f"标签={', '.join(group['tags'])}；发生：{', '.join(f'`{oid}`' for oid in group['occurrence_ids'])}"
        )
        for member in group["members"]:
            lines.append(
                f"    - `{member['occurrence_id']}` 原始类型=`{member['original_kind']}` "
                f"原值=`{_dash(member['original_token'])}` 原判定={_decision_cn(member['original_decision'])} "
                f"→ 终点=`{_dash(member['final_wire_kind'])}:{_dash(member['final_token'])}` "
                f"首失=`{_stage_label(member['first_loss_stage'])}` "
                f"判定={_decision_cn(member['decision'])}"
                f"{'（资格翻转）' if member['eligibility_changed'] else ''}"
            )
    if len(dangerous) > len(shown):
        lines.append(f"- … 其余 {len(dangerous) - len(shown)} 个危险组见 `collisions.json`")
    lines.append("")
    preserved_examples = [
        group for group in informational if "same_numeric_value_types_preserved" in group["tags"]
    ][:10]
    if preserved_examples:
        lines.append("### 类型不同但数值相同、Canonical 路径完整保留的组（示例）")
        lines.append("")
        for group in preserved_examples:
            lines.append(
                f"- [{group['path']}] `{group['endpoint_numeric_key']}`："
                f"{', '.join(f'`{oid}`' for oid in group['occurrence_ids'])} "
                f"原始类型={', '.join(group['original_kinds'])}"
            )
        lines.append("")

    lines.append("## 6. 复现方式")
    lines.append("")
    lines.append("```sh")
    lines.append("# 固定事件小集（快速核对叙事中的全部事故件）")
    lines.append(
        ".venv/bin/python -m measurement_handoff.cli demo --out measurement_handoff_output/demo"
    )
    lines.append("# 十万条混合测量 + 分卷/次序一致性 + 64 MiB 内存预算（完整验收电池）")
    lines.append(".venv/bin/python -m measurement_handoff.cli check")
    lines.append("# 任意两次运行的结果比对")
    lines.append(".venv/bin/python -m measurement_handoff.cli compare RUN_A/results RUN_B/results")
    lines.append("# 单独测量十万条流水线的追踪内存峰值")
    lines.append(".venv/bin/python -m measurement_handoff.cli memory-probe --total 100000")
    lines.append("```")
    lines.append("")
    return "\n".join(lines) + "\n"


def write_report(out_dir: str | Path) -> Path:
    out_dir = Path(out_dir)
    path = out_dir / "report.md"
    path.write_text(render_report(out_dir), encoding="utf-8")
    return path
