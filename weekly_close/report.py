"""Render the outgoing reconciliation documents (出件).

The outgoing package is the externally visible result of one ingestion run and
always separates the four real scopes — additions, corrections, cancellations
and rejections — plus duplicate uploads and the coverage/retention decisions.
Every item carries the original workbook coordinate that supports it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .engine import RunReport
from .model import jsonable
from .store import atomic_write_json


def _coord(source: dict[str, Any] | None) -> str:
    if not source:
        return ""
    if source.get("id_coord"):
        return str(source["id_coord"])
    sheet = source.get("source_sheet") or ""
    row = source.get("source_row") or ""
    return f"{sheet}!R{row}" if row else sheet


def _format_change(before: dict[str, Any] | None, after: dict[str, Any] | None,
                   fields: list[str]) -> str:
    parts = []
    for field in fields:
        old = (before or {}).get(field, "")
        new = (after or {}).get(field, "")
        parts.append(f"{field}: {old!r}→{new!r}")
    return "; ".join(parts)


def render_outgoing_markdown(run: RunReport) -> str:
    summary = run.summary()
    lines: list[str] = []
    lines.append("# 供应商周报出件 · 对账变更清单")
    lines.append("")
    lines.append(f"- 运行编号：`{run.run_id}`")
    lines.append(f"- 开始：{run.started_at}；结束：{run.finished_at}")
    lines.append(f"- 收件目录：`{run.inbox}`")
    lines.append(f"- 账册目录：`{run.state_dir}`")
    lines.append("")
    lines.append("## 运行汇总")
    lines.append("")
    lines.append("| 指标 | 数量 |")
    lines.append("| --- | --- |")
    labels = {
        "batches_total": "上传批次总数",
        "batches_accepted": "接受批次",
        "batches_rejected": "拒绝批次",
        "batches_duplicate": "重复上传（不增版次/交易）",
        "additions": "真实新增记录",
        "corrections": "更正记录",
        "cancellations": "撤销记录",
        "batch_rejections": "批次级拒绝",
        "row_rejections": "行级拒绝/排除",
    }
    for key, label in labels.items():
        lines.append(f"| {label} | {summary.get(key, 0)} |")
    lines.append("")

    accepted = [o for o in run.outcomes if o.status == "accepted"]
    rejected = [o for o in run.outcomes if o.status == "rejected"]
    duplicates = [o for o in run.outcomes if o.status == "duplicate"]

    # ------------------------------------------------------------- additions
    lines.append("## 一、真实新增（add）")
    lines.append("")
    add_items = [(outcome, scope, item) for outcome in accepted for scope in outcome.scopes
                 for item in scope.additions]
    if add_items:
        lines.append("| 供应方 | 服务日 | 区域 | 记录号 | 新增值（规范字段） | 原件坐标 | 批次/版次 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for outcome, scope, item in add_items:
            after = item.after or {}
            value_preview = ", ".join(f"{k}={v}" for k, v in after.items() if v not in ("", None))
            lines.append(
                f"| {item.supplier} | {item.service_day} | {item.region or ''} | {item.record_id} | "
                f"{value_preview[:120]} | {_coord(item.source)} | {outcome.file_name} / {outcome.edition} |"
            )
    else:
        lines.append("（无）")
    lines.append("")

    # ---------------------------------------------------------- corrections
    lines.append("## 二、更正（correct，旧值→新值）")
    lines.append("")
    correct_items = [(outcome, scope, item) for outcome in accepted for scope in outcome.scopes
                     for item in scope.corrections]
    if correct_items:
        lines.append("| 供应方 | 服务日 | 记录号 | 变更字段 | 旧值→新值 | 新件坐标 | 原账证据 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for outcome, scope, item in correct_items:
            change_text = _format_change(item.before, item.after, item.changed_fields)
            lines.append(
                f"| {item.supplier} | {item.service_day} | {item.record_id} | "
                f"{', '.join(item.changed_fields)} | {change_text[:160]} | {_coord(item.source)} | "
                f"{_coord(item.prior_source)} |"
            )
    else:
        lines.append("（无）")
    lines.append("")

    # ----------------------------------------------------------- cancellations
    lines.append("## 三、撤销（cancel，完整新版覆盖范围内消失的记录）")
    lines.append("")
    cancel_items = [(outcome, scope, item) for outcome in accepted for scope in outcome.scopes
                    for item in scope.cancellations]
    if cancel_items:
        lines.append(
            "> 撤销仅发生在签明完整的全量新版所实际覆盖的服务日内；"
            "未被新版覆盖的服务日（如原周二来件）保持原版可查。"
        )
        lines.append("")
        lines.append("| 供应方 | 服务日 | 区域 | 记录号 | 撤销前值 | 原账坐标 | 撤销依据（新件） |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for outcome, scope, item in cancel_items:
            before = item.before or {}
            preview = ", ".join(f"{k}={v}" for k, v in before.items() if v not in ("", None))
            basis = f"{outcome.file_name}（{outcome.edition}）覆盖 {scope.service_day} 且不含该记录"
            lines.append(
                f"| {item.supplier} | {item.service_day} | {item.region or ''} | {item.record_id} | "
                f"{preview[:120]} | {_coord(item.prior_source)} | {basis} |"
            )
    else:
        lines.append("（无）")
    lines.append("")

    # ------------------------------------------------------------- rejections
    lines.append("## 四、拒绝范围（reject，不入账/不撤账）")
    lines.append("")
    if rejected:
        lines.append("### 4.1 批次级拒绝（覆盖证明不完整等）")
        lines.append("")
        lines.append("| 文件 | 供应方/版次 | 拒绝原因 | 说明 | 覆盖证据 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for outcome in rejected:
            batch_rejections = [r for r in outcome.rejections if r.level == "batch"]
            for rejection in batch_rejections:
                coverage = outcome.coverage or {}
                evidence = (
                    f"complete={coverage.get('complete')}；reasons={','.join(coverage.get('reasons', []))}；"
                    f"segments={coverage.get('segment_count')}；first_page_blank={coverage.get('first_page_blank')}"
                )
                lines.append(
                    f"| {outcome.file_name} | {outcome.supplier} / {outcome.edition} | "
                    f"{', '.join(rejection.reason_codes)} | {rejection.detail[:120]} | {evidence} |"
                )
        lines.append("")
    row_rejections = [
        (outcome, rejection)
        for outcome in run.outcomes
        for rejection in outcome.rejections
        if rejection.level == "row" and outcome.status in ("accepted", "rejected")
    ]
    if row_rejections:
        lines.append("### 4.2 行级拒绝与排除（尾部总计疑似交易号等）")
        lines.append("")
        lines.append("| 来源文件 | 坐标 | 原因 | 事实 |")
        lines.append("| --- | --- | --- | --- |")
        for outcome, rejection in row_rejections:
            lines.append(
                f"| {outcome.file_name} | {rejection.target} | {', '.join(rejection.reason_codes)} | "
                f"{rejection.detail[:200]} |"
            )
        lines.append("")
    if not rejected and not row_rejections:
        lines.append("（无）")
        lines.append("")

    # ------------------------------------------------------------ duplicates
    lines.append("## 五、重复上传（幂等）")
    lines.append("")
    if duplicates:
        lines.append("| 文件 | 指纹 | 首次处理状态 | 结果 |")
        lines.append("| --- | --- | --- | --- |")
        for outcome in duplicates:
            lines.append(
                f"| {outcome.file_name} | `{outcome.sha256[:16]}…` | {outcome.original_status} | "
                "识别为同一批字节，未新增版次或交易 |"
            )
        lines.append("")
    else:
        lines.append("（本次运行无重复上传）")
        lines.append("")

    # ------------------------------------------------- coverage / retention
    lines.append("## 六、覆盖证明与实际替换日")
    lines.append("")
    lines.append("| 文件 | 类型 | 签署 | 摘要校验 | 声明覆盖日 | 页段 | 裁决 | 实际替换范围 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for outcome in accepted + rejected + duplicates:
        coverage = outcome.coverage or {}
        days = ", ".join(day for day in coverage.get("declared_days", [])) or "—"
        if outcome.status == "duplicate":
            swapped = f"重复上传，本次未替换（首次状态 {outcome.original_status}）"
        else:
            swapped = ", ".join(f"{scope.supplier}/{scope.service_day}→{scope.edition_uid or scope.seq}"
                                for scope in outcome.scopes) or "（无）"
        verdict = "接受" if outcome.status == "accepted" else (
            "拒绝" if outcome.status == "rejected" else f"重复（首次 {outcome.original_status}）")
        lines.append(
            f"| {outcome.file_name} | {outcome.report_kind} | "
            f"{'是:' + str(coverage.get('signer')) if coverage.get('signed') else '否'} | "
            f"{coverage.get('digest_verified') if coverage.get('digest_verified') is not None else '—'} | "
            f"{days} | {coverage.get('segment_count', 0)} | {verdict} | {swapped[:120]} |"
        )
    lines.append("")

    lines.append("## 七、中断可见性与当前对外版本")
    lines.append("")
    lines.append(
        "新版仅在覆盖证明充分确证后于单个事务内切换 `(供应方, 服务日)` 指针；"
        "提交前中断会整体回滚，对外仍读取完整旧版。重复上传不产生新版次。"
    )
    lines.append("")
    lines.append("| 供应方 | 服务日 | 当前版次UID | 序号 | 报表版次 | 方式 | 记录数 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for view in run.published:
        lines.append(
            f"| {view.get('supplier')} | {view.get('service_day')} | "
            f"{view.get('current_edition_uid')} | {view.get('seq')} | {view.get('edition_label')} | "
            f"{view.get('kind')} | {view.get('record_count')} |"
        )
    lines.append("")
    lines.append("逐条坐标对账见 `reconciliation.md` / `reconciliation.json`。")
    lines.append("")
    return "\n".join(lines)


def write_run_artifacts(run: RunReport, reconciliation: dict[str, Any], out_dir: str | Path) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    outgoing_json = out / "outgoing.json"
    outgoing_md = out / "outgoing.md"
    recon_json = out / "reconciliation.json"
    recon_md = out / "reconciliation.md"
    published_json = out / "published_view.json"

    atomic_write_json(outgoing_json, run.to_dict())
    outgoing_md.write_text(render_outgoing_markdown(run), encoding="utf-8")
    atomic_write_json(recon_json, reconciliation)
    from .reconcile import render_reconciliation_markdown
    recon_md.write_text(render_reconciliation_markdown(reconciliation), encoding="utf-8")
    atomic_write_json(published_json, run.published)
    return {
        "outgoing_json": outgoing_json,
        "outgoing_md": outgoing_md,
        "reconciliation_json": recon_json,
        "reconciliation_md": recon_md,
        "published_json": published_json,
    }
