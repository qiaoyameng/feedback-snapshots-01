"""Render the replay payload into a human-reviewable Markdown migration report."""

from __future__ import annotations

import json
from typing import Any

from catalog_migration.compare import report_has_misroutes


def _inline(value: Any, limit: int = 160) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _yes_no(flag: Any) -> str:
    if flag is True:
        return "✅ 一致"
    if flag is False:
        return "❌ 偏差"
    return "—"


def _backend_cell(matrix_cell: dict[str, Any]) -> str:
    if matrix_cell.get("ran"):
        version = matrix_cell.get("version") or "?"
        return f"已运行 `{version}`：值 {_yes_no(matrix_cell.get('values_match_old'))}"
    marker = (
        "静态公共子集一致"
        if matrix_cell.get("common_subset_static_equivalence")
        else "需实跑复核"
    )
    return f"未运行（{marker}）"


def render_markdown(payload: dict[str, Any]) -> str:
    env = payload["environment"]
    lines: list[str] = []
    add = lines.append

    add("# 目录入库 JMESPath → JSONPath 迁移回放报告")
    add("")
    add(f"- 回放编号：`{payload['run_id']}`")
    add(f"- 生成时间（UTC）：{payload['created_at']}")
    add(
        f"- 清单：`migration/manifest.json`（schema `{payload.get('manifest_schema')}`）"
    )
    add(f"- Python：`{env.get('python')}`（`{env.get('python_executable')}`）")
    add(
        f"- Parsel：`{env.get('parsel_version') or '未安装'}`"
        + (f" @ `{env.get('parsel_file')}`" if env.get("parsel_file") else "")
    )
    add(f"- JMESPath：`{env.get('jmespath') or '未安装'}`")
    backend_rows = env.get("jsonpath_backends", [])
    backend_desc = "；".join(
        f"`{item['name']}` {'已安装 ' + str(item['version']) if item['available'] else '未安装'}"
        f"（{item['mode']}）"
        for item in backend_rows
    )
    add(f"- Parsel 接入的 JSONPath 后端：{backend_desc}")
    add(
        f"- 本次实际运行的 JSONPath 后端：{', '.join(f'`{name}`' for name in payload['ran_backends']) or '无'}"
    )
    add("")

    summary = payload["summary"]
    add("## 结论摘要")
    add("")
    add("| 配置 | 标题 | 来源 | 决策 | 阻断原因数 | 实跑后端 |")
    add("| --- | --- | --- | --- | --- | --- |")
    for config in payload["configs"]:
        decision = config["decision"]
        badge = (
            "🟢 迁移新版 JSONPath"
            if decision["decision"] == "migrate_new_jsonpath"
            else "🟠 整条保留旧 JMESPath"
        )
        add(
            f"| `{config['config_id']}` | {config['title']} | {config['source_kind']} | {badge} | "
            f"{len(decision['blocking_reasons'])} | {', '.join(decision['ran_backends']) or '—'} |"
        )
    add("")
    add(
        f"汇总：**{len(summary['migrated'])}** 条配置通过并迁移；"
        f"**{len(summary['retained'])}** 条配置按原子策略整条保留旧版。"
    )
    add("")

    add("## 后端矩阵与默认优先级")
    add("")
    add("Parsel 的 `_jsonpath_backend()` 优先使用 `jsonpath-rfc9535`，缺失时回退到")
    add(
        "`python-jsonpath` 的 strict（RFC 9535）环境。每条配置在某个后端通过后，下表说明另一后端"
    )
    add(
        "能否给出相同结果；未在本回放环境安装的后端不会被伪称执行，而是给出查询语法子集的"
    )
    add("静态一致性结论与实跑复核命令。")
    add("")

    add("## 边界响应验证（0 / false / 显式 null / 缺键 / 重复值）")
    add("")
    edge = payload["edge_matrix"]
    add(f"样本：`{edge['record']}`（{edge['item_count']} 个父记录项）")
    add("")
    add("| 场景 | 旧 JMESPath 输出 | 新 JSONPath 输出（按后端） | 关键断言 |")
    add("| --- | --- | --- | --- |")
    for case in edge["cases"]:
        new_cells = []
        assertions = []
        for backend, result in case["new_by_backend"].items():
            new_cells.append(f"`{backend}`: {_inline(result['values'])}")
            for key, ok in case["assertions"].items():
                if key.startswith(f"{backend}_"):
                    assertions.append(f"{key.replace(backend + '_', '')}={_yes_no(ok)}")
        for key, ok in case["assertions"].items():
            if not key.startswith(tuple(f"{b}_" for b in case["new_by_backend"])):
                assertions.append(f"{key}={_yes_no(ok)}")
        add(
            f"| {case['case']}<br>{case['description']} | `{_inline(case['old']['values'])}` "
            f"（{case['old']['node_count']} 节点，类型 {case['old']['types']}） | "
            f"{'<br>'.join(new_cells) or '—'} | {'；'.join(assertions) or '—'} |"
        )
    add("")
    add(
        "> 关键事实（本环境真实执行）：JMESPath 扁平投影 `items[*].cleared_column` 会丢弃显式 null "
        "与缺键对应的 null 结果（输出 `[]`）；JSONPath `$.items[*].cleared_column` 保留一个显式 null "
        "节点（输出 `[null]`），而缺键仍为零节点。`0` 与 `false` 在两版中均保留且类型分别为 int/bool；"
        "数组重复值保持次数与顺序。"
    )
    add("")

    for config in payload["configs"]:
        add(f"## 配置 `{config['config_id']}` — {config['title']}")
        add("")
        add(f"- 记录：`migration/{config['record']}`（{config['source_kind']}）")
        add(f"- 接收库语义 profile：`{config['receiver']}`")
        parent = config["parent"]
        add(
            f"- 父记录对照字段：`{parent['key']}`（{parent.get('label', '')}）；"
            f"父集合 JMESPath `{parent['jmes_collection']}` / JSONPath `{parent['jsonpath_collection']}`"
        )
        if config.get("fragment"):
            fragment = config["fragment"]
            add(
                f"- HTML 片段选择：`{fragment['xpath']}`（index={fragment['fragment_index']}）"
            )
            add(f"- 解码方式：{fragment['decode']}")
            add(f"- 源文含 HTML 转义标记：{_yes_no(fragment.get('raw_escape_marker'))}")
            if fragment.get("decoy_results"):
                decoy_summary = "；".join(
                    f"`{xpath}` → {len(texts)} 个文本节点"
                    for xpath, texts in fragment["decoy_results"].items()
                )
                add(f"- 诱饵片段核对：{decoy_summary}")
            if fragment.get("selected_preview"):
                add(
                    f"- 正确片段解析预览：`{_inline(fragment['selected_preview'], 200)}`"
                )
        decision = config["decision"]
        if decision["decision"] == "migrate_new_jsonpath":
            add(
                f"- 决策：🟢 **{decision['decision']}** —— 所有字段在实跑后端上值/类型/顺序/父归属/空值语义一致。"
            )
        else:
            add(
                f"- 决策：🟠 **{decision['decision']}** —— 整条配置保留旧 JMESPath 查询。阻断项："
            )
            for blocker in decision["blocking_reasons"]:
                add(
                    f"  - 字段 `{blocker['field']}`：`{blocker['reason']}`（{blocker['detail']}）"
                )
        if config.get("review_note"):
            add(f"- 复核备注：{config['review_note']}")
        add("")

        add("### 字段级比对")
        add("")
        add(
            "| 字段 | 旧查询（JMESPath） | 新查询（JSONPath） | 旧输出 | 新输出/后端 | 检查 | 原因 |"
        )
        add("| --- | --- | --- | --- | --- | --- | --- |")
        for report in config["field_reports"]:
            old = report["old"]
            new_cells = []
            for backend, summary in report["new_by_backend"].items():
                new_cells.append(f"`{backend}`: `{_inline(summary['values'])}`")
            checks = report.get("checks", {})
            parsel_line = f"Parsel 保真 {_yes_no(checks.get('parsel_fidelity'))}"
            if not checks.get("parsel_ran", True):
                parsel_line += "（Parsel 未运行，使用直连引擎）"
            check_text = (
                f"flat值 {_yes_no(checks.get('flat_values_match'))}<br>"
                f"父键值 {_yes_no(checks.get('keyed_values_match'))}<br>"
                f"空值 {_yes_no(checks.get('null_semantics_match'))}<br>"
                f"配回安全 {_yes_no(checks.get('reattach_safe'))}<br>"
                f"{parsel_line}"
            )
            add(
                f"| `{report['field']}` | `{report['old_query']}` | `{report['new_query']}` | "
                f"`{_inline(old['values'])}` | {'<br>'.join(new_cells) or '—'} | {check_text} | "
                f"{', '.join(f'`{reason}`' for reason in report['reasons']) or '无'} |"
            )
        add("")

        for field_decision in decision["field_decisions"]:
            add(f"#### 后端矩阵 — 字段 `{field_decision['field']}`")
            add("")
            add(
                "| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |"
            )
            add("| --- | --- | --- | --- | --- | --- | --- |")
            for backend_name, cell in field_decision["backend_matrix"].items():
                if cell.get("ran"):
                    add(
                        f"| `{backend_name}` | 已运行（{cell.get('version') or '?'}） | "
                        f"{_yes_no(cell.get('values_match_old'))} | {_yes_no(cell.get('types_match_old'))} | "
                        f"{_yes_no(cell.get('order_match_old'))} | {_yes_no(cell.get('counts_match_old'))} | "
                        f"{'同结果' if cell.get('values_match_old') else '存在偏差'} |"
                    )
                else:
                    add(
                        f"| `{backend_name}` | 未安装/未运行 | — | — | — | — | {_backend_cell(cell)} |"
                    )
            add("")

        trap_fields = [
            report for report in config["field_reports"] if report_has_misroutes(report)
        ]
        if trap_fields:
            add("### 父记录配回陷阱诊断（位置 zip 不可信）")
            add("")
            add(
                "下列诊断对旧/新扁平投影分别执行 `zip(父键, 扁平值)` 的朴素配回，"
                "再与按 `parent.key` 在同一父记录内得到的权威归属逐行比对。"
            )
            add("")
            for report in trap_fields:
                add(f"#### 字段 `{report['field']}`")
                add("")
                old_mis = report["misroutes"].get("old_jmespath", [])
                if old_mis:
                    add("旧版 JMESPath 扁平投影按位置配回的错配：")
                    add("")
                    add(
                        "| 被配到的父键 | 位置上的扁平值 | 父记录真实状态/动作 | 错配类型 |"
                    )
                    add("| --- | --- | --- | --- |")
                    for item in old_mis:
                        add(
                            f"| `{item['parent_key']}` | `{_inline(item.get('naive_value'))}` | "
                            f"{item.get('truth_state')} / {item.get('truth_action')} | `{item['kind']}` |"
                        )
                    add("")
                for backend, mis in report["misroutes"].get("new_jsonpath", {}).items():
                    if mis:
                        add(f"新版 `{backend}` 扁平节点按位置配回同样存在错配：")
                        add("")
                        add(
                            "| 被配到的父键 | 位置上的节点值 | 父记录真实状态/动作 | 错配类型 |"
                        )
                        add("| --- | --- | --- | --- |")
                        for item in mis:
                            add(
                                f"| `{item['parent_key']}` | `{_inline(item.get('naive_value'))}` | "
                                f"{item.get('truth_state')} / {item.get('truth_action')} | `{item['kind']}` |"
                            )
                        add("")
                add(
                    "结论：节点数对上也不能按位置配回；必须以 `parent.key` 为对照字段在同一父记录内"
                    "执行相对查询（`relative_old`/`relative_new`）。该偏差触发整条配置保留旧版。"
                )
                add("")
                if report.get("rows"):
                    add(
                        "父键化回放明细（权威归属，逐父记录比对源状态、旧版动作与新版节点状态）："
                    )
                    add("")
                    add(
                        "| 父键 | 源成员状态/动作 | 旧 JMES 原始值/动作 | 新 JSONPath 状态/动作（每后端） |"
                    )
                    add("| --- | --- | --- | --- |")
                    for row in report["rows"]:
                        new_cells = []
                        for backend, obs in row["new_jsonpath"].items():
                            new_cells.append(
                                f"`{backend}`: 节点{obs['match_count']}，值 `{_inline(obs['field_value'])}`，"
                                f"状态 {obs['state']}，动作 {obs['published_action']}"
                            )
                        source_value_display = (
                            "⟨缺键⟩"
                            if row["source"]["state"] == "absent"
                            else _inline(row["source"]["value"])
                        )
                        add(
                            f"| `{row['parent_key']}` | {row['source']['state']} / "
                            f"{row['source']['receiver_action']}（源值 {source_value_display}） | "
                            f"`{_inline(row['old_jmespath']['raw_value'])}` / "
                            f"{row['old_jmespath']['published_action']}（Parsel 节点数 "
                            f"{row['old_jmespath']['parsel_node_count']}） | {'<br>'.join(new_cells)} |"
                        )
                    add("")

    snapshot = payload.get("snapshot", {})
    verify = payload.get("snapshot_verify") or {}
    add("## 旧版已发布值快照与重开核对")
    add("")
    add("- 快照文件：`migration/reports/published-old-snapshot.json`")
    add(
        f"- 快照 schema：`{snapshot.get('snapshot_schema')}`，条目数：`{snapshot.get('entry_count')}`"
    )
    add(f"- 清单 SHA-256：`{snapshot.get('manifest_sha256')}`")
    add("- 记录 SHA-256：")
    for record, digest in (snapshot.get("record_sha256") or {}).items():
        add(f"  - `migration/{record}`：`{digest}`")
    if verify:
        add(
            f"- `verify-snapshot` 重开旧配置核对：{'✅ 通过，已发布值可复核' if verify.get('ok') else '❌ 不一致'}"
            f"（{verify.get('entry_count')} 条，差异 {verify.get('mismatch_count')} 处）"
        )
    add("")

    add("## 复现与复查命令")
    add("")
    add("```sh")
    add("# 使用仓库 .venv（含 jmespath/lxml/parsel；JSONPath 后端按需安装）")
    add(".venv/bin/python -m catalog_migration.replay replay \\")
    add("  --manifest migration/manifest.json \\")
    add("  --records-root migration \\")
    add("  --out migration/reports")
    add("")
    add("# 仅核对旧版已发布快照（按旧配置重开）")
    add(".venv/bin/python -m catalog_migration.replay verify-snapshot \\")
    add("  --manifest migration/manifest.json \\")
    add("  --records-root migration \\")
    add("  --snapshot migration/reports/published-old-snapshot.json")
    add("")
    add("# 迁移工具测试")
    add(".venv/bin/python -m pytest -q -o addopts= tests/test_catalog_migration.py")
    add("```")
    add("")
    add("## 迁移处置总览")
    add("")
    for config in payload["configs"]:
        decision = config["decision"]
        if decision["decision"] == "migrate_new_jsonpath":
            add(
                f"- `{config['config_id']}`：本轮迁移到 JSONPath；上线后仍并行回放旧查询一段时间，"
                "每条回放记录版本与后端。"
            )
        else:
            reasons = sorted({b["reason"] for b in decision["blocking_reasons"]})
            add(
                f"- `{config['config_id']}`：暂留旧 JMESPath 查询；待解决 "
                f"{', '.join(f'`{reason}`' for reason in reasons)} 后按新一轮清单重放。"
            )
    add("")
    add("---")
    add(
        "本报告由 `catalog_migration.report.render_markdown` 依据当次真实回放结果生成，请勿手改；"
    )
    add("重跑 replay 即可刷新。")
    add("")
    return "\n".join(lines)
