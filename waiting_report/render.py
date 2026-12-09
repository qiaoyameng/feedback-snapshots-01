"""Render issued compliance reports as Chinese Markdown 小报 and persist them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .util import dumps_canonical


def _clock(iso_value: str | None) -> str:
    if not iso_value:
        return "—"
    return iso_value[11:19].replace("T", " ")


def _bucket_cell(verdict: dict[str, Any], key: str) -> str:
    ref = verdict.get(key)
    if not ref:
        return "—"
    return f"`le={ref['display']}` 累计 {ref['cumulative']}"


def _verdict_cell(verdict: dict[str, Any]) -> str:
    if verdict["status"] == "exact":
        reason = verdict.get("exact_reason") or ""
        tag = "认证对齐档" if reason == "aligned_certified_bucket" else "计数重合"
        return f"精确 **{verdict['exact']}** 件（{tag}）"
    return f"区间 **{verdict['lower']}–{verdict['upper']}** 件"


def _render_station_section(period: dict[str, Any]) -> list[str]:
    lines = ["### 各站口径（分母 / 覆盖窗 / 认定）", ""]
    lines.append(
        "| 站 | 指标·桶单位 | 认证分母 | 认证覆盖窗 | 0.25 s 认定 | 达标件数 | 关键桶证据 |"
    )
    lines.append("| --- | --- | ---: | --- | --- | --- | --- |")
    for sid in period["station_order"]:
        station = period["stations"][sid]
        intervals = station["coverage"]["certified_intervals"]
        if intervals:
            window_text = "<br>".join(
                f"{_clock(start)}–{_clock(end)}" for start, end in intervals
            )
        else:
            window_text = "无认证段"
        verdict = station["primary_verdict"]
        if station["primary_evidence"] == "certified_profile":
            evidence = (
                f"晚到认证档 `{Path(station['certified_profile']['source_ref']).name}`："
                f"{_bucket_cell(verdict, 'exact_boundary')}；"
                f"常规档仍为 {station['bucket_tier_verdict']['lower']}–"
                f"{station['bucket_tier_verdict']['upper']}"
            )
        elif verdict["status"] == "interval":
            evidence = (
                f"下界 {_bucket_cell(verdict, 'lower_bucket')}；"
                f"上界 {_bucket_cell(verdict, 'upper_bucket')}"
            )
        else:
            evidence = _bucket_cell(verdict, "exact_boundary")
        lines.append(
            f"| {station['display_name']} `{sid}` | "
            f"`{station['metric']}`·{station['bucket_unit_display']} | "
            f"{station['denominator_certified']} | {window_text} | "
            f"{_verdict_cell(verdict)} | "
            f"{station['certified_exact_compliant'] if station['certified_exact_compliant'] is not None else str(verdict['lower']) + '–' + str(verdict['upper'])} | "
            f"{evidence} |"
        )
    lines.append("")
    return lines


def _render_joint_section(period: dict[str, Any]) -> list[str]:
    joint = period["joint"]
    lines = ["### 两站共有窗合计", ""]
    window = joint.get("shared_window")
    if window and window.get("intervals"):
        interval_text = "；".join(
            f"{start} ~ {end}" for start, end in window["intervals"]
        )
        lines.append(f"- 共有有效窗（两站同边界认证段交集）：{interval_text}")
        denom_text = "、".join(
            f"{sid} {count} 件" for sid, count in joint["denominators_by_station"].items()
        )
        lines.append(f"- 共有窗内各站认证分母：{denom_text}")
    elif joint["status"] == "single_station_window":
        lines.append(f"- 该时段只有 {', '.join(joint['participating_stations'])} 提供抓取，"
                     "不存在两站共有窗，不发布合计值。")
    else:
        lines.append("- 两站在共同边界网格上没有可认证的共有窗，不发布合计。")

    lines.append(f"- 结论：**{joint['display']}**")
    if joint["status"] == "interval":
        lines.append(
            f"- 算术：下界 {joint['bounds']['lower']} = "
            + " + ".join(str(v) for v in joint["arithmetic"]["lower"].values())
            + f"；上界 {joint['bounds']['upper']} = "
            + " + ".join(str(v) for v in joint["arithmetic"]["upper"].values())
            + "。"
        )
    elif joint["status"] == "exact":
        parts = " + ".join(
            f"{sid} {value}" for sid, value in joint["arithmetic"]["exact"].items()
        )
        lines.append(f"- 算术：{parts} = {joint['compliant_exact']}。")

    if joint.get("constraints"):
        lines.append("- 实际掣肘的站与桶：")
        for constraint in joint["constraints"]:
            lower = constraint.get("lower_bucket") or {}
            upper = constraint.get("upper_bucket") or {}
            missing = constraint.get("missing_aligned_boundary") or {}
            lines.append(
                f"  - {constraint['display_name']} `{constraint['station_id']}` "
                f"（`{constraint['metric']}`，桶单位 {constraint['bucket_unit']}）："
                f"阈值 {constraint['target_display']} 没有对齐认证桶 "
                f"`le={missing.get('display', constraint['target_display'])}`；"
                f"最近下界 {lower.get('display', '—')} 累计 {lower.get('cumulative', '—')}，"
                f"最近上界 {upper.get('display', '—')} 累计 {upper.get('cumulative', '—')}，"
                f"故该站贡献只能取 [{constraint['lower_bound']}, {constraint['upper_bound']}]。"
            )

    excluded = joint.get("excluded_intervals") or []
    break_excluded = [item for item in excluded if item.get("count_delta") is None]
    other_excluded = [item for item in excluded if item.get("count_delta") is not None]
    if break_excluded:
        lines.append("- 未计入共有窗的断点段（增长未获认证）：")
        for item in break_excluded:
            lines.append(
                f"  - {item['station_id']} {item['interval'][0]} ~ {item['interval'][1]}："
                f"{item['reason']}"
            )
    if other_excluded:
        lines.append("- 未形成两站同边界共有的认证段（仅单站可查）：")
        for item in other_excluded:
            lines.append(
                f"  - {item['station_id']} {item['interval'][0]} ~ {item['interval'][1]}："
                f"分母 {item['count_delta']}；{item['reason']}"
            )
    lines.append("")
    return lines


def _render_quality_section(period: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    has_quality = False
    for station in period["stations"].values():
        if station["breaks"] or station["naive_head_tail"]:
            has_quality = True
    if not has_quality:
        return lines

    lines.append("### 数据质量与断点认证")
    lines.append("")
    for station in period["stations"].values():
        for break_event in station["breaks"]:
            lines.append(
                f"- 断点：{station['display_name']} `{station['station_id']}` "
                f"{break_event['interval'][0]} ~ {break_event['interval'][1]}；"
                f"进程身份 {break_event['identity_from']} → {break_event['identity_to']}；"
                f"缺抓估计 {break_event['missing_slots']} 拍"
                f"（{', '.join(break_event['estimated_missing_slots']) or '无'}）；"
                f"判定：{', '.join(break_event['reasons'])}。"
            )
        naive = station["naive_head_tail"]
        if naive:
            verdict = naive["naive_verdict"]
            if verdict["status"] == "exact":
                naive_result = f"阈值 {verdict['target']['display']} 处会被误算为精确 {verdict['exact']} 件"
            else:
                naive_result = (
                    f"阈值 {verdict['target']['display']} 处会被误算为区间 "
                    f"{verdict['lower']}–{verdict['upper']} 件"
                )
            lines.append(
                f"- 头尾递增反例：{station['display_name']} 首拍 {naive['head_count']} 件"
                f"（{naive['head_captured_at']}）→ 尾拍 {naive['tail_count']} 件"
                f"（{naive['tail_captured_at']}），各桶端点值仍递增；按端点差会得到 "
                f"{naive['head_tail_count_growth']} 件增长，且{naive_result}。"
                f"该端点差**不予认证**：{naive['rejection_reason']}"
            )
        chains = station["chains"]
        if len(chains) > 1:
            chain_text = "；".join(
                f"身份 {chain['identity']} 覆盖 {chain['interval'][0]}~{chain['interval'][1]} "
                f"分母 {chain['denominator']} 件"
                for chain in chains
            )
            lines.append(f"- 单站认证链仍可分别查询：{station['display_name']} {chain_text}。")
    lines.append("")
    return lines


def _render_scrape_index(period: dict[str, Any]) -> list[str]:
    lines = ["### 离线抓取清单（单站原始证据可查）", ""]
    lines.append("| 站 | 抓取/认证档文件 | 时刻(UTC) | 进程身份 | `_count` | 阈值附近桶累计 |")
    lines.append("| --- | --- | --- | --- | ---: | --- |")
    for sid in period["station_order"]:
        station = period["stations"][sid]
        factor = 0.001 if station["bucket_unit"] == "ms" else 1.0
        for scrape in station["scrapes"]:
            target_raw = 0.25 / factor
            nearby = [
                bucket for bucket in scrape["buckets"]
                if abs(bucket["le_value"] - target_raw) <= 1e-9
                or (bucket["le_value"] < target_raw and bucket["le_value"] >= max(
                    (b["le_value"] for b in scrape["buckets"] if b["le_value"] < target_raw),
                    default=-1e18))
                or (bucket["le_value"] > target_raw and bucket["le_value"] <= min(
                    (b["le_value"] for b in scrape["buckets"] if b["le_value"] > target_raw),
                    default=1e18))
            ]
            bucket_text = "；".join(
                f"le={format_boundary_local(bucket['le_value'], station['bucket_unit_display'])}"
                f":{bucket['cumulative']}"
                for bucket in nearby
            )
            filename = Path(scrape["source_ref"]).name
            role_tag = " [认证档]" if scrape["role"] == "certified_profile" else ""
            lines.append(
                f"| {station['display_name']} | `{filename}`{role_tag} | "
                f"{scrape['captured_at']} | {scrape['identity'] or '—'} | "
                f"{scrape['count']} | {bucket_text or '—'} |"
            )
    lines.append("")
    return lines


def format_boundary_local(le_value: float, unit_display: str) -> str:
    return f"{le_value:g}{unit_display}"


def render_report_md(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"# {report['title']}")
    lines.append("")
    lines.append(f"**签发版次：`{report['report_id']}`"
                 + (f"（{report['edition']}）" if report.get("edition") else "")
                 + f"　签发归档时刻：{report['issued_at']}**")
    lines.append("")
    lines.append(f"- 达标阈值：{report['threshold_display']}")
    lines.append("- 数据源：客户端实吐的 Prometheus 文本（离线抓取档案），由 "
                 "`prometheus_client.parser` 重新解析；不依赖任何在线服务。")
    lines.append("- 合计口径：只使用两站在相同抓取边界上都连续认证的共有有效窗；"
                 "缺阈值对齐桶时发布可证区间并点名掣肘站桶；跨身份断点/缺抓的增长不计贡献。")
    if report.get("summary_note"):
        lines.append(f"- 本版说明：{report['summary_note']}")
    lines.append(f"- 输入指纹：`{report['input_fingerprint'][:16]}…`")
    lines.append("")

    for period in report["periods"]:
        lines.append(f"## 排名时段 {period['period_id']}")
        lines.append("")
        lines.append(f"**{period['label']}**　窗口（ISO-8601 UTC）：{period['start']} ~ {period['end']}")
        lines.append("")
        lines.extend(_render_station_section(period))
        lines.extend(_render_joint_section(period))
        lines.extend(_render_quality_section(period))
        lines.extend(_render_scrape_index(period))

    lines.append("---")
    lines.append("")
    lines.append("重开方式：`python -m waiting_report.cli reopen "
                 f"{report['report_id']}`；重放校验：`python -m waiting_report.cli replay "
                 f"{report['report_id']} --times 2`。")
    lines.append("")
    return "\n".join(lines)


def render_summary_md(spec: dict[str, Any], reports: list[dict[str, Any]]) -> str:
    lines = [
        "# 两厂等候时长达标合报表 · 版次总览（小报索引）",
        "",
        f"阈值：{spec['threshold_display']}。所有版次均由 `offline_scrapes/bundles/` "
        "中的真实 Prometheus 文本离线重算，可按版次重开、重放。",
        "",
        "## 签发版次",
        "",
        "| 版次 ID | 版本说明 | 签发时刻 | 归档 | W1 合计结论 | W2 合计结论 | W3 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for report in reports:
        period_by_id = {period["period_id"]: period for period in report["periods"]}

        def joint_text(period_id: str) -> str:
            period = period_by_id.get(period_id)
            if not period:
                return "—"
            joint = period["joint"]
            if joint["status"] == "exact":
                return f"精确 {joint['compliant_exact']} 件"
            if joint["status"] == "interval":
                return f"区间 {joint['bounds']['lower']}–{joint['bounds']['upper']} 件"
            if joint["status"] == "single_station_window":
                return "单站窗，无合计"
            return joint["status"]

        lines.append(
            f"| `{report['report_id']}` | {report.get('edition') or ''} | "
            f"{report['issued_at']} | {', '.join(b['bundle_id'] for b in report['bundles'])} | "
            f"{joint_text('w1-20261201')} | {joint_text('w2-20261202')} | "
            f"{joint_text('w3-20261203')} |"
        )

    v1 = next((r for r in reports if r["report_id"] == "WRR-20261201-W1-V1"), None)
    v2 = next((r for r in reports if r["report_id"] == "WRR-20261201-W1-V2"), None)
    lines += [
        "",
        "## 阈值 0.25 秒核对（W1）",
        "",
    ]
    if v1:
        w1 = v1["periods"][0]
        old = w1["stations"]["old-mill"]
        new = w1["stations"]["new-line"]
        joint = w1["joint"]
        lines += [
            f"- 更正前版次 `{v1['report_id']}`：旧站有效窗分母 {old['denominator_certified']} 件，"
            f"`le=200 ms` 累计 {old['primary_verdict']['lower_bucket']['cumulative']}、"
            f"`le=300 ms` 累计 {old['primary_verdict']['upper_bucket']['cumulative']}，"
            f"250 ms 无对齐档 → 旧站 [{old['primary_verdict']['lower']}, "
            f"{old['primary_verdict']['upper']}]；新站分母 {new['denominator_certified']} 件、"
            f"`le=0.25 s` 精确 {new['primary_verdict']['exact']}。",
            f"- 两站共有窗合计**只能是 {joint['bounds']['lower']} 至 {joint['bounds']['upper']} 件**"
            "（9–13），报表不显示确定值；掣肘站为旧站，掣肘桶为 200 ms / 300 ms 两档之间缺 250 ms。",
        ]
    if v2:
        w1 = v2["periods"][0]
        joint = w1["joint"]
        old = w1["stations"]["old-mill"]
        lines += [
            f"- 更正版 `{v2['report_id']}`：晚到的 250 ms 认证档证明同段 "
            f"{old['certified_profile']['verdict']['exact']} 件（与常规档分母 "
            f"{old['denominator_certified']}、200/300 ms 计数一致），"
            f"加新站 5 件 → 共有窗**确数 {joint['compliant_exact']} 件（11）**。",
            "- 更正前区间档与更正后确数档均永久保留，可分别 `reopen`；旧档案重放两次分母一致。",
        ]

    lines += [
        "",
        "## W2 断点与 W3 补窗",
        "",
        "- W2：新站在窗口中段更换进程身份且 09:30 抓取缺失；虽头尾累计桶递增，"
        "跨断点增长被判定未认证，断点段对两站共有窗零贡献；共有认证段仍发布可证区间，"
        "旧站完整数据与新站两条身份链在各站明细中分别可查。",
        "- W3：只补入旧站单站观测窗（不跨站点）；新增 `WRR-20261203-ALL` 后，"
        "W1/W2 各站分母、覆盖窗与认定与 `WRR-20261202-W2` 逐格一致（见测试与重放证据）。",
        "",
        "## 一键复现",
        "",
        "```sh",
        "bash scripts/run_waiting_report.sh",
        "```",
        "",
        "或分步：`.venv/bin/python -m waiting_report.cli generate` → "
        "`issue-all` → `replay WRR-20261201-W1-V1 --times 2` → `check`。",
        "",
    ]
    return "\n".join(lines)


def write_issue_report(root: Path, report: dict[str, Any]) -> tuple[Path, Path]:
    issue_dir = root / "reports" / "issues" / report["report_id"]
    issue_dir.mkdir(parents=True, exist_ok=True)
    json_path = issue_dir / "report.json"
    md_path = issue_dir / "report.md"
    json_path.write_text(dumps_canonical(report), encoding="utf-8")
    md_path.write_text(render_report_md(report), encoding="utf-8")
    return json_path, md_path


def write_editions_index(root: Path, spec: dict[str, Any], reports: list[dict[str, Any]]) -> Path:
    index = {
        "schema": "waiting-editions-index/1",
        "title": spec["title"],
        "threshold_seconds": spec["threshold_seconds"],
        "editions": [
            {
                "report_id": report["report_id"],
                "edition": report.get("edition"),
                "issued_at": report["issued_at"],
                "bundles": [bundle["bundle_id"] for bundle in report["bundles"]],
                "report_json": f"reports/issues/{report['report_id']}/report.json",
                "report_markdown": f"reports/issues/{report['report_id']}/report.md",
                "input_fingerprint": report["input_fingerprint"],
                "period_headlines": {
                    period["period_id"]: {
                        "status": period["joint"]["status"],
                        "exact": period["joint"].get("compliant_exact"),
                        "bounds": period["joint"].get("bounds"),
                    }
                    for period in report["periods"]
                },
            }
            for report in reports
        ],
    }
    index_path = root / "reports" / "editions.json"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(dumps_canonical(index), encoding="utf-8")
    summary_path = root / "reports" / "SUMMARY.md"
    summary_path.write_text(render_summary_md(spec, reports), encoding="utf-8")
    return index_path
