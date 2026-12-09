"""用 xlsxwriter 生成“真实可追加”的签约工作簿。

每个案例工作簿包含同一套页签：封面与发行说明、月度汇总（正式页，公式与
引擎缓存值同写）、有效参与行（规范投影）、资格台账、签约明细、版本与更正、
范围优先级、签发台账、对账、争议与待核，R3 另附前版留存页。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import xlsxwriter

from .domain import (
    ENGINE_VERSION,
    STATUS_LABELS,
    STATUS_ACHIEVED,
    STATUS_PENDING,
    STATUS_NO_QUALIFICATION,
    STATUS_ZERO_SIGNED,
    QUAL_STATUS_LABELS,
    SIGN_STATUS_LABELS,
    Evaluation,
    MonthStat,
)
from .scenarios import CaseBundle, REL_R2_MOVE

HEADER_BG = "#1F4E79"
TITLE_FG = "#1F4E79"
OK_BG = "#C6EFCE"
OK_FG = "#006100"
ZERO_BG = "#FFEB9C"
ZERO_FG = "#9C6500"
NA_BG = "#E7E6E6"
NA_FG = "#595959"
PEND_BG = "#FFC7CE"
PEND_FG = "#9C0006"
DRAFT_BG = "#F2F2F2"

SHORT_STATUS = {
    "achieved": "可统计",
    "zero_signed": "有资格未签约",
    "no_qualification": "无可用资格",
    "pending_review": "待核",
}

KIND_LABELS = {
    "initial_issuance": "初版发行",
    "move_signing": "晚更正A·迁走签约",
    "amend_scope_range": "晚更正B·范围更正",
    "approve_exit": "资格批准退出",
    "shift_withdrawal": "收班真实撤回",
    "append_batch": "追加明细批次",
    "void_signing": "签约作废(留痕)",
    "resend": "更正重发(幂等)",
    "copy_duplicate_removed": "复制副本处置",
}

APPROVAL_LABELS = {"draft": "草稿(不进正式页)", "approved": "已批准", "issued": "已发行"}
PAPER_TYPE_LABELS = {"summary": "月度汇总纸件", "signing": "签约纸件", "notice": "待核通知"}

HEADROOM = 200


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _status_style(workbook: xlsxwriter.Workbook, status: str) -> dict[str, Any]:
    if status == STATUS_PENDING:
        return {"bg": PEND_BG, "fg": PEND_FG, "bold": True}
    if status == STATUS_NO_QUALIFICATION:
        return {"bg": NA_BG, "fg": NA_FG, "bold": True}
    if status == STATUS_ZERO_SIGNED:
        return {"bg": ZERO_BG, "fg": ZERO_FG, "bold": True}
    return {"bg": OK_BG, "fg": OK_FG, "bold": True}


def build_case_workbook(
    bundle: CaseBundle,
    evaluation: Evaluation,
    out_path: str | Path,
    *,
    release_index: list[dict[str, Any]] | None = None,
    built_at: str | None = None,
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    built_at = built_at or _now()

    workbook = xlsxwriter.Workbook(str(out_path))
    workbook.set_properties(
        {
            "title": f"GSB1109-PERSONAL-62969 签约达成率工作簿 - {bundle.release_label}",
            "author": "GSB1109 signing workbook engine",
            "comments": "稳定身份+版本链+范围优先级去重；汇总公式缓存与离线缓存同源。",
        }
    )
    workbook.set_calc_mode("auto")

    fmt_title = workbook.add_format({"bold": True, "font_size": 15, "font_color": TITLE_FG})
    fmt_banner_pending = workbook.add_format(
        {"bold": True, "font_size": 11, "font_color": PEND_FG, "bg_color": PEND_BG, "border": 1}
    )
    fmt_banner_info = workbook.add_format({"italic": True, "font_size": 10, "font_color": "#404040"})
    fmt_meta = workbook.add_format({"font_size": 9, "font_color": "#595959"})
    fmt_header = workbook.add_format(
        {"bold": True, "font_color": "white", "bg_color": HEADER_BG, "border": 1, "align": "center", "valign": "vcenter", "text_wrap": True}
    )
    fmt_cell = workbook.add_format({"border": 1, "valign": "top", "text_wrap": True, "font_size": 10})
    fmt_cell_center = workbook.add_format({"border": 1, "align": "center", "valign": "vcenter", "font_size": 10})
    fmt_month = workbook.add_format({"border": 1, "align": "center", "valign": "vcenter", "bold": True, "font_size": 10})
    fmt_num = workbook.add_format({"border": 1, "align": "center", "valign": "vcenter", "font_size": 10, "num_format": "0"})
    fmt_pct = workbook.add_format({"border": 1, "align": "center", "valign": "vcenter", "font_size": 10, "num_format": "0.0%"})
    fmt_pct_text = workbook.add_format({"border": 1, "align": "center", "valign": "vcenter", "bold": True, "font_size": 10})
    fmt_section = workbook.add_format({"bold": True, "font_size": 12, "font_color": TITLE_FG})
    fmt_kv_key = workbook.add_format({"bold": True, "bg_color": "#DDEBF7", "border": 1, "valign": "vcenter", "font_size": 10})
    fmt_kv_val = workbook.add_format({"border": 1, "valign": "vcenter", "text_wrap": True, "font_size": 10})
    fmt_note = workbook.add_format({"font_size": 9, "font_color": "#404040", "text_wrap": True, "valign": "top"})
    fmt_draft_row = workbook.add_format({"border": 1, "valign": "top", "text_wrap": True, "font_size": 10, "bg_color": DRAFT_BG, "italic": True})
    fmt_conflict_row = workbook.add_format({"border": 1, "valign": "top", "text_wrap": True, "font_size": 10, "bg_color": PEND_BG})
    fmt_audit = workbook.add_format({"border": 1, "valign": "top", "text_wrap": True, "font_size": 9})

    status_formats = {
        code: workbook.add_format(
            {"border": 1, "align": "center", "valign": "vcenter", "bold": True, "font_size": 10,
             "bg_color": style["bg"], "font_color": style["fg"]}
        )
        for code, style in (
            (STATUS_ACHIEVED, _status_style(workbook, STATUS_ACHIEVED)),
            (STATUS_ZERO_SIGNED, _status_style(workbook, STATUS_ZERO_SIGNED)),
            (STATUS_NO_QUALIFICATION, _status_style(workbook, STATUS_NO_QUALIFICATION)),
            (STATUS_PENDING, _status_style(workbook, STATUS_PENDING)),
        )
    }

    _write_cover(workbook, bundle, evaluation, built_at, fmt_title, fmt_banner_pending, fmt_banner_info,
                 fmt_meta, fmt_header, fmt_cell, fmt_cell_center, fmt_month, fmt_num, fmt_pct,
                 fmt_pct_text, fmt_section, fmt_kv_key, fmt_kv_val, fmt_note, status_formats)
    summary_sheet = _write_summary(workbook, bundle, evaluation, fmt_title, fmt_meta, fmt_header,
                                   fmt_cell, fmt_cell_center, fmt_month, fmt_num, fmt_pct,
                                   fmt_pct_text, fmt_note, status_formats)
    _write_canonical_rows(workbook, evaluation, fmt_header, fmt_cell, fmt_cell_center,
                          fmt_conflict_row)
    _write_qual_ledger(workbook, bundle, fmt_header, fmt_cell, fmt_cell_center, fmt_draft_row)
    projection_by_key, projection_by_id = _sign_projection_maps(evaluation)
    _write_sign_ledger(workbook, bundle, projection_by_key, projection_by_id,
                       fmt_header, fmt_cell, fmt_cell_center, fmt_draft_row, fmt_conflict_row)
    _write_corrections(workbook, bundle, fmt_header, fmt_audit, fmt_cell_center)
    _write_scope_policy(workbook, bundle, fmt_header, fmt_cell, fmt_cell_center)
    _write_papers(workbook, bundle, fmt_header, fmt_audit, fmt_cell_center)
    _write_reconciliation(workbook, bundle, evaluation, built_at, release_index, fmt_title,
                         fmt_meta, fmt_header, fmt_cell, fmt_cell_center, fmt_num, fmt_pct_text,
                         fmt_section, fmt_note, status_formats)
    _write_conflicts(workbook, bundle, fmt_title, fmt_header, fmt_audit, fmt_cell_center,
                      fmt_conflict_row, fmt_note)
    if bundle.case_id == "CASE-R3-PENDING" and bundle.previous:
        _write_previous_version(workbook, bundle, fmt_title, fmt_header, fmt_cell, fmt_cell_center,
                                fmt_num, fmt_pct, fmt_pct_text, fmt_note, status_formats)

    workbook.close()
    return out_path


def _write_cover(workbook, bundle, evaluation, built_at, fmt_title, fmt_banner_pending,
                  fmt_banner_info, fmt_meta, fmt_header, fmt_cell, fmt_cell_center, fmt_month,
                  fmt_num, fmt_pct, fmt_pct_text, fmt_section, fmt_kv_key, fmt_kv_val,
                  fmt_note, status_formats) -> None:
    sheet = workbook.add_worksheet("封面与发行说明")
    sheet.set_column("A:A", 16)
    sheet.set_column("B:F", 22)
    sheet.merge_range(0, 0, 0, 5, "GSB1109-PERSONAL-62969 签约达成率工作簿", fmt_title)
    if evaluation.release_status == STATUS_PENDING:
        sheet.merge_range(1, 0, 1, 5, f"⚠ {bundle.summary_banner}", fmt_banner_pending)
        sheet.set_row(1, 30)
    else:
        sheet.merge_range(1, 0, 1, 5, bundle.summary_banner, fmt_banner_info)

    kv_rows = [
        ("任务编号", "GSB1109-PERSONAL-62969（签约工作簿月达成率一致性与版本对账）"),
        ("案例", bundle.title),
        ("发行版本", f"{bundle.release_id} ｜ {bundle.release_label}"),
        ("发行状态", "待核·不得作为确定月率发行" if evaluation.release_status == STATUS_PENDING else "正式发行（可离线对账）"),
        ("生成时间", built_at),
        ("规范参与行指纹", evaluation.fingerprint),
        ("引擎版本", ENGINE_VERSION),
    ]
    row = 3
    for key, value in kv_rows:
        sheet.write(row, 0, key, fmt_kv_key)
        sheet.merge_range(row, 1, row, 5, value, fmt_kv_val)
        sheet.set_row(row, 22 if len(value) < 60 else 34)
        row += 1

    row += 1
    sheet.write(row, 0, "本版月度结论（与「月度汇总」公式缓存、离线缓存同源同版）", fmt_section)
    row += 1
    headers = ["业务月", "统计状态", "分母(去重名额)", "签约分子", "达成率分数", "达成率"]
    for col, header in enumerate(headers):
        sheet.write(row, col, header, fmt_header)
    row += 1
    for stat in evaluation.months:
        sheet.write(row, 0, stat.month, fmt_month)
        sheet.write(row, 1, SHORT_STATUS[stat.status], status_formats[stat.status])
        sheet.write(row, 2, stat.denominator, fmt_num)
        sheet.write(row, 3, stat.numerator, fmt_num)
        sheet.write(row, 4, stat.rate_text, fmt_pct_text if stat.rate_value is None else fmt_cell_center)
        if stat.rate_value is None:
            sheet.write(row, 5, stat.rate_text, status_formats[stat.status])
        else:
            sheet.write_number(row, 5, stat.rate_value, fmt_pct)
        row += 1

    row += 1
    rules = [
        "对账口径：每个签约/资格有稳定身份；更正只追加新版本，重发按幂等键忽略、不增件。",
        "月度名额按 (业务月, 资格稳定ID) 去重；跨部门签收按经批准的范围优先级在任一月份只占一个有效名额。",
        "状态分流：0/n 是“有资格未签约”；分母为 0 是“无可用资格·无从统计”，显示独立状态而非 0；争议不可消解时标“待核”并保留前版。",
        "离线读取：openpyxl.load_workbook(path, data_only=True) 读取公式缓存值；或解压 xlsx 解析 xl/worksheets/*.xml 中 <f>/<v>。",
        "继续追加：在「资格台账」「签约明细」按列追加版本化行（稳定ID不变、新版本号递增），汇总公式预留 200 行区间；也可用 python -m gsb_signing.cli append 重建主册。",
        "纸件回查：「签发台账」保留每张纸件的当时快照取值与有效范围，更正不改写已签发纸件记录。",
    ]
    for rule in rules:
        sheet.merge_range(row, 0, row, 5, "• " + rule, fmt_note)
        sheet.set_row(row, 26)
        row += 1
    sheet.freeze_panes(2, 0)


def _summary_range_end(evaluation: Evaluation) -> int:
    # 有效参与行表头占 Excel 第 1 行；数据行从第 2 行开始；追加 200 行预留。
    return len(evaluation.slots) + 1 + HEADROOM


def _write_summary(workbook, bundle, evaluation, fmt_title, fmt_meta, fmt_header, fmt_cell,
                   fmt_cell_center, fmt_month, fmt_num, fmt_pct, fmt_pct_text, fmt_note,
                   status_formats):
    sheet = workbook.add_worksheet("月度汇总")
    widths = [13, 16, 15, 11, 12, 12, 11, 46]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    sheet.merge_range(0, 0, 0, 7, "月度达成率汇总（可发行正式页）", fmt_title)
    sheet.merge_range(1, 0, 1, 7,
                      f"发行 {bundle.release_id} ｜ 状态 "
                      f"{'待核' if evaluation.release_status == STATUS_PENDING else '正式发行'} ｜ "
                      f"指纹 {evaluation.fingerprint}", fmt_meta)

    headers = ["业务月", "统计状态", "资格分母\n(去重名额)", "签约分子", "月达成率", "达成率分数", "争议名额", "口径说明"]
    header_row = 3
    for col, header in enumerate(headers):
        sheet.write(header_row, col, header, fmt_header)
    sheet.set_row(header_row, 30)

    end = _summary_range_end(evaluation)
    first_data_row = header_row + 1  # 0-based = 4 -> Excel 行号 5
    notes = {
        STATUS_ACHIEVED: lambda s: f"去重后 {s.denominator} 个有效名额、{s.numerator} 个已签；跨部门签收已按范围优先级消解",
        STATUS_ZERO_SIGNED: lambda s: f"有 {s.denominator} 个可用资格但本月无有效签约，达成率 0/{s.denominator}=0%（不是无资格）",
        STATUS_NO_QUALIFICATION: lambda s: "本月完全没有可用资格，无从统计；独立状态“无可用资格”，率记 — 而不是 0",
        STATUS_PENDING: lambda s: f"本月 {s.conflict_slots} 个名额存在双区域挂接争议，无法按优先级唯一消解，正式率标待核；确定值以前版为准",
    }
    for index, stat in enumerate(evaluation.months):
        row = first_data_row + index
        excel_row = row + 1
        sheet.write(row, 0, stat.month, fmt_month)
        status_formula = (
            f"=IF(G{excel_row}>0,\"待核\","
            f"IF(C{excel_row}=0,\"无可用资格\","
            f"IF(D{excel_row}=0,\"有资格未签约\",\"可统计\")))"
        )
        sheet.write_formula(row, 1, status_formula, status_formats[stat.status],
                            SHORT_STATUS[stat.status])
        den_formula = (
            f"=COUNTIFS('有效参与行'!$A$2:$A${end},$A{excel_row},"
            f"'有效参与行'!$G$2:$G${end},1)"
        )
        sheet.write_formula(row, 2, den_formula, fmt_num, stat.denominator)
        num_formula = (
            f"=SUMIFS('有效参与行'!$H$2:$H${end},"
            f"'有效参与行'!$A$2:$A${end},$A{excel_row})"
        )
        sheet.write_formula(row, 3, num_formula, fmt_num, stat.numerator)
        rate_formula = f'=IF(B{excel_row}="待核","待核",IF(C{excel_row}=0,"—",D{excel_row}/C{excel_row}))'
        if stat.rate_value is None:
            sheet.write_formula(row, 4, rate_formula, fmt_pct_text, stat.rate_text)
        else:
            sheet.write_formula(row, 4, rate_formula, fmt_pct, stat.rate_value)
        sheet.write(row, 5, stat.rate_text, fmt_pct_text if stat.rate_value is not None else status_formats[stat.status])
        conflict_formula = (
            f"=COUNTIFS('有效参与行'!$A$2:$A${end},$A{excel_row},"
            f"'有效参与行'!$I$2:$I${end},\"<>OK\")"
        )
        sheet.write_formula(row, 6, conflict_formula, fmt_num, stat.conflict_slots)
        sheet.write(row, 7, notes[stat.status](stat), fmt_cell)
        sheet.set_row(row, 30)

    note_row = first_data_row + len(evaluation.months) + 1
    footer_notes = [
        "注 1：C/D/G 列为公式，缓存值由同一引擎按「有效参与行」计算并写入；工作簿设置 fullCalcOnLoad，Excel 首次打开即重算且与缓存一致。",
        "注 2：公式区间预留至第 %d 行；在「有效参与行」或台账追加同月份行后，重算即可纳入（建议通过 gsb_signing 追加流程保持投影同源）。" % end,
        "注 3：本页是可发行正式页；草稿、中间态、复制副本、已剔除主张只出现在审计/争议页，不进入本页任何数值。",
    ]
    for offset, text in enumerate(footer_notes):
        sheet.merge_range(note_row + offset, 0, note_row + offset, 7, text, fmt_note)
        sheet.set_row(note_row + offset, 18)
    sheet.freeze_panes(header_row + 1, 0)
    return sheet


def _write_canonical_rows(workbook, evaluation, fmt_header, fmt_cell, fmt_cell_center, fmt_conflict_row):
    sheet = workbook.add_worksheet("有效参与行")
    headers = ["业务月", "资格稳定ID", "资格版本", "胜出范围", "分组", "胜出签约ID",
               "计入分母", "计入分子", "名额状态", "主张与优先级明细", "行指纹"]
    widths = [11, 17, 9, 16, 12, 15, 9, 9, 22, 60, 18]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    for col, header in enumerate(headers):
        sheet.write(0, col, header, fmt_header)
    for index, slot in enumerate(evaluation.slots):
        row = index + 1
        is_conflict = slot.conflict_code is not None
        row_fmt = fmt_conflict_row if is_conflict else fmt_cell
        center_fmt = fmt_conflict_row if is_conflict else fmt_cell_center
        claims_text = "；".join(
            f"{claim['region']}/{claim['dept']} {claim['sign_id']}@{claim['sign_version']}"
            f"[{claim['scope_name']},优先级{claim['priority_rank'] if claim['priority_rank'] is not None else '未批准'},"
            f"{claim['status_label']}]"
            for claim in slot.claims
        ) or "（无签约主张）"
        if slot.winner_sign_id:
            claims_text += f"  ⇒ 胜出 {slot.winner_sign_id} / {slot.winner_scope}"
        if is_conflict:
            claims_text += f"  ⇒ 争议 {slot.conflict_code}：不计数，转「争议与待核」"
        values = [
            slot.month, slot.qual_id, slot.qual_version, slot.scope_code, slot.group,
            slot.winner_sign_id or "", int(slot.counts_denominator), int(slot.counts_numerator),
            slot.conflict_code or "OK", claims_text, slot.row_hash,
        ]
        for col, value in enumerate(values):
            sheet.write(row, col, value, center_fmt if col in (0, 2, 6, 7, 8, 10) else row_fmt)
    sheet.autofilter(0, 0, len(evaluation.slots), len(headers) - 1)
    sheet.freeze_panes(1, 0)


def _chain_text(qual) -> str:
    return "；".join(f"{code}={rank}" for code, rank in qual.approved_scopes) or "（按全局优先级表）"


def _write_qual_ledger(workbook, bundle, fmt_header, fmt_cell, fmt_cell_center, fmt_draft_row):
    sheet = workbook.add_worksheet("资格台账")
    headers = ["资格稳定ID", "版本", "更正/退出单号", "业务月(有效归属)", "分组", "主批准范围",
               "范围优先级链", "范围修订版", "适用起", "适用止", "状态", "签发证据",
               "生效发行", "幂等键", "备注"]
    widths = [17, 6, 20, 15, 12, 16, 40, 14, 12, 12, 16, 34, 18, 22, 46]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    for col, header in enumerate(headers):
        sheet.write(0, col, header, fmt_header)
    ordered = sorted(bundle.quals, key=lambda q: (q.qual_id, q.version))
    for index, qual in enumerate(ordered):
        row = index + 1
        is_draft = qual.status == "draft"
        row_fmt = fmt_draft_row if is_draft else fmt_cell
        center_fmt = fmt_draft_row if is_draft else fmt_cell_center
        values = [
            qual.qual_id, qual.version, qual.correction_id or "", qual.month, qual.group,
            qual.scope_code, _chain_text(qual), qual.range_revision, qual.valid_from,
            qual.valid_to or "—", QUAL_STATUS_LABELS.get(qual.status, qual.status),
            qual.evidence, qual.release_id, qual.idem_key or "", qual.note,
        ]
        for col, value in enumerate(values):
            sheet.write(row, col, value, center_fmt if col in (1, 3, 8, 9, 10) else row_fmt)
    sheet.autofilter(0, 0, len(ordered), len(headers) - 1)
    sheet.freeze_panes(1, 0)


def _sign_projection_maps(evaluation: Evaluation) -> tuple[dict[tuple[str, int], str], dict[str, str]]:
    by_key: dict[tuple[str, int], str] = {}
    by_id: dict[str, str] = {}
    for slot in evaluation.slots:
        for claim in slot.claims:
            text = f"{slot.month}（名额 {slot.qual_id}）"
            by_key[(claim["sign_id"], claim["sign_version"])] = text
            by_id.setdefault(claim["sign_id"], text)
    for excluded in evaluation.excluded_rows:
        if excluded.get("kind") in ("signing", "signing_claim") and "stable_id" in excluded:
            by_id.setdefault(excluded["stable_id"], f"未计入：{excluded['reason']}")
    return by_key, by_id


def _write_sign_ledger(workbook, bundle, projection_by_key, projection_by_id, fmt_header, fmt_cell,
                       fmt_cell_center, fmt_draft_row, fmt_conflict_row):
    from .domain import resolve_current_sign_versions

    sheet = workbook.add_worksheet("签约明细")
    headers = ["签约稳定ID", "版本", "关联资格ID", "关联资格版本", "原始签约日期",
               "签约版本归属月", "当前规范投影", "区域", "签收部门/范围", "范围优先级",
               "状态", "纸件编号", "更正单号", "生效发行", "行类型", "复制来源", "备注"]
    widths = [15, 6, 17, 11, 13, 14, 34, 11, 20, 10, 10, 17, 18, 18, 16, 16, 44]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    for col, header in enumerate(headers):
        sheet.write(0, col, header, fmt_header)
    ordered = sorted(bundle.signs, key=lambda s: (s.sign_id, s.version, s.row_kind))
    current_signs = resolve_current_sign_versions(bundle.signs)
    for index, sign in enumerate(ordered):
        row = index + 1
        is_copy = sign.row_kind == "copy_duplicate"
        row_fmt = fmt_draft_row if is_copy else fmt_cell
        center_fmt = fmt_draft_row if is_copy else fmt_cell_center
        if is_copy:
            projected = "复制副本·已剔除（同一稳定身份只认当前有效版本）"
        elif (sign.sign_id, sign.version) in projection_by_key:
            projected = projection_by_key[(sign.sign_id, sign.version)]
        else:
            current = current_signs.get(sign.sign_id)
            current_text = projection_by_id.get(sign.sign_id, "未进入规范投影")
            if current is not None and sign.version < current.version:
                projected = f"历史版本留存；当前有效 v{current.version} 投影：{current_text}"
            else:
                projected = current_text
        rank = ""
        qual = next((q for q in bundle.quals if q.qual_id == sign.qual_id and q.version == sign.qual_version), None)
        if qual is None:
            current = [q for q in bundle.quals if q.qual_id == sign.qual_id and q.status != "draft"]
            qual = max(current, key=lambda q: q.version) if current else None
        if qual is not None:
            rank = qual.priority_of(sign.scope_code) or ""
        values = [
            sign.sign_id, sign.version, sign.qual_id, sign.qual_version if sign.qual_version is not None else "—",
            sign.sign_date, sign.attrib_month, projected, sign.region,
            f"{sign.dept} / {sign.scope_code}", rank if rank != "" else "未批准",
            SIGN_STATUS_LABELS.get(sign.status, sign.status), sign.paper_doc,
            sign.correction_id or "", sign.release_id,
            "复制副本(不计入)" if is_copy else "正式版本", sign.copy_of or "—", sign.note,
        ]
        for col, value in enumerate(values):
            sheet.write(row, col, value, center_fmt if col in (1, 4, 5, 9, 10, 14) else row_fmt)
    sheet.autofilter(0, 0, len(ordered), len(headers) - 1)
    sheet.freeze_panes(1, 0)


def _write_corrections(workbook, bundle, fmt_header, fmt_audit, fmt_cell_center):
    sheet = workbook.add_worksheet("版本与更正")
    headers = ["事件/单号", "类型", "幂等键", "涉及稳定ID", "版本变化", "批准状态",
               "发生/批准时间", "生效发行", "重发次数", "处理结果", "影响正式汇总", "说明"]
    widths = [22, 20, 24, 26, 52, 16, 16, 18, 9, 30, 12, 52]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    for col, header in enumerate(headers):
        sheet.write(0, col, header, fmt_header)
    for index, record in enumerate(bundle.corrections):
        row = index + 1
        values = [
            record.event_id, KIND_LABELS.get(record.kind, record.kind), record.idem_key,
            "、".join(record.target_ids), record.version_change,
            APPROVAL_LABELS.get(record.approval_state, record.approval_state),
            record.occurred_at, record.release_id, record.resend_count, record.result,
            "否（仅审计）" if not record.enters_official_page else "是", record.detail,
        ]
        for col, value in enumerate(values):
            sheet.write(row, col, value, fmt_cell_center if col in (1, 5, 8, 10) else fmt_audit)
    sheet.autofilter(0, 0, len(bundle.corrections), len(headers) - 1)
    sheet.freeze_panes(1, 0)


def _write_scope_policy(workbook, bundle, fmt_header, fmt_cell, fmt_cell_center):
    sheet = workbook.add_worksheet("范围优先级")
    headers = ["范围代码", "范围名称", "优先级(小=高)", "批准文号", "状态", "说明"]
    widths = [18, 30, 14, 28, 22, 56]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    for col, header in enumerate(headers):
        sheet.write(0, col, header, fmt_header)
    for index, policy in enumerate(bundle.scope_policies):
        row = index + 1
        values = [policy.scope_code, policy.scope_name, policy.priority_rank,
                  policy.approval_doc, policy.status, policy.note]
        for col, value in enumerate(values):
            sheet.write(row, col, value, fmt_cell_center if col in (2, 4) else fmt_cell)
    sheet.freeze_panes(1, 0)


def _write_papers(workbook, bundle, fmt_header, fmt_audit, fmt_cell_center):
    sheet = workbook.add_worksheet("签发台账")
    headers = ["纸件编号", "纸件类型", "发行版本", "签发日期", "关联稳定ID", "当时月率快照",
               "原值明细（不可改写）", "有效业务月范围", "有效日期范围", "范围版本", "状态", "回查指引"]
    widths = [18, 14, 18, 12, 24, 34, 56, 20, 34, 12, 24, 40]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    for col, header in enumerate(headers):
        sheet.write(0, col, header, fmt_header)
    for index, paper in enumerate(bundle.papers):
        row = index + 1
        snapshot = "；".join(f"{month}={value}" for month, value in paper.snapshot.items())
        values = [
            paper.paper_id, PAPER_TYPE_LABELS.get(paper.paper_type, paper.paper_type),
            paper.release_id, paper.issued_at, "、".join(paper.target_ids), snapshot,
            paper.values_text, paper.scope_months, paper.valid_dates, paper.range_revision,
            paper.state, paper.lookup_hint,
        ]
        for col, value in enumerate(values):
            sheet.write(row, col, value, fmt_cell_center if col in (2, 3, 9) else fmt_audit)
    sheet.autofilter(0, 0, len(bundle.papers), len(headers) - 1)
    sheet.freeze_panes(1, 0)


def _write_reconciliation(workbook, bundle, evaluation, built_at, release_index, fmt_title,
                          fmt_meta, fmt_header, fmt_cell, fmt_cell_center, fmt_num, fmt_pct_text,
                          fmt_section, fmt_note, status_formats):
    sheet = workbook.add_worksheet("对账")
    for col, width in enumerate([12, 16, 15, 12, 10, 15, 12, 10, 15, 15, 14, 12, 14]):
        sheet.set_column(col, col, width)
    sheet.merge_range(0, 0, 0, 12, "离线对账：汇总公式缓存 × 引擎独立计算 × 离线缓存", fmt_title)
    sheet.merge_range(1, 0, 1, 12,
                      f"发行 {bundle.release_id} ｜ 指纹 {evaluation.fingerprint} ｜ 生成 {built_at} ｜ "
                      "离线读取：openpyxl data_only=True 或解析 xl/worksheets XML 的 <f>/<v>", fmt_meta)

    headers = ["业务月", "汇总页状态\n(公式缓存)", "汇总分母\n(公式缓存)", "引擎分母", "分母差异",
               "汇总分子\n(公式缓存)", "引擎分子", "分子差异", "缓存分母", "缓存分子",
               "状态(同源)", "状态比对", "结论"]
    header_row = 3
    for col, header in enumerate(headers):
        sheet.write(header_row, col, header, fmt_header)
    sheet.set_row(header_row, 30)
    summary_first_excel_row = 5  # 月度汇总首张数据行的 Excel 行号
    for index, stat in enumerate(evaluation.months):
        row = header_row + 1 + index
        excel_row = row + 1
        src_row = summary_first_excel_row + index
        sheet.write(row, 0, stat.month, fmt_cell_center)
        sheet.write_formula(row, 1, f"='月度汇总'!B{src_row}", status_formats[stat.status],
                            SHORT_STATUS[stat.status])
        sheet.write_formula(row, 2, f"='月度汇总'!C{src_row}", fmt_num, stat.denominator)
        sheet.write(row, 3, stat.denominator, fmt_num)
        sheet.write_formula(row, 4, f"=C{excel_row}-D{excel_row}", fmt_num, 0)
        sheet.write_formula(row, 5, f"='月度汇总'!D{src_row}", fmt_num, stat.numerator)
        sheet.write(row, 6, stat.numerator, fmt_num)
        sheet.write_formula(row, 7, f"=F{excel_row}-G{excel_row}", fmt_num, 0)
        sheet.write(row, 8, stat.denominator, fmt_num)
        sheet.write(row, 9, stat.numerator, fmt_num)
        sheet.write(row, 10, SHORT_STATUS[stat.status], status_formats[stat.status])
        sheet.write_formula(row, 11, f'=IF(B{excel_row}=J{excel_row},"一致","不一致")',
                            fmt_cell_center, "一致")
        sheet.write_formula(
            row, 12,
            f'=IF(AND(E{excel_row}=0,H{excel_row}=0,L{excel_row}="一致"),"对账一致","对账异常")',
            fmt_cell_center, "对账一致",
        )

    next_row = header_row + 1 + len(evaluation.months) + 2
    sheet.write(next_row, 0, "发行与离线缓存对照（各自发行均可独立取得）", fmt_section)
    next_row += 1
    index_headers = ["发行版本", "工作簿", "离线缓存", "发行状态", "各月快照"]
    for col, header in enumerate(index_headers):
        sheet.write(next_row, col, header, fmt_header)
    next_row += 1
    for item in release_index or []:
        snapshot = "；".join(f"{m}={t}" for m, t in item.get("snapshot", {}).items())
        values = [item.get("release_id", ""), item.get("workbook", ""), item.get("cache", ""),
                  item.get("status", ""), snapshot]
        for col, value in enumerate(values):
            sheet.write(next_row, col, value, fmt_cell if col == 4 else fmt_cell_center)
        sheet.set_row(next_row, 28)
        next_row += 1
    next_row += 1
    sheet.merge_range(next_row, 0, next_row, 12,
                      "说明：本页 C/F/B 列是工作簿公式的缓存值（xlsxwriter 写入的 <v>），D/G 与 I/J 来自同一引擎评估与发行缓存；"
                      "差异列恒为 0 即对账一致。离线缓存 JSON 位于 deliverables/cache 与各 releases/<发行>/ 目录。",
                      fmt_note)
    sheet.freeze_panes(header_row + 1, 0)


def _write_conflicts(workbook, bundle, fmt_title, fmt_header, fmt_audit, fmt_cell_center,
                     fmt_conflict_row, fmt_note):
    sheet = workbook.add_worksheet("争议与待核")
    headers = ["争议ID", "业务月", "名额(资格ID)", "区域主张A", "签约A", "区域主张B", "签约B",
               "触发事件", "优先级处置与引擎判定", "发行状态", "处置要求"]
    widths = [12, 10, 17, 12, 15, 12, 15, 34, 46, 16, 40]
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)
    sheet.merge_range(0, 0, 0, len(headers) - 1, "争议挂接与范围优先级消解记录", fmt_title)
    for col, header in enumerate(headers):
        sheet.write(1, col, header, fmt_header)
    if not bundle.conflicts:
        sheet.merge_range(2, 0, 2, len(headers) - 1,
                          "本发行无未消解争议：所有跨部门签收均按经批准的范围优先级唯一消解，"
                          "一个资格在任一月份只占一个有效名额（消解明细见「有效参与行」主张列与「版本与更正」）。",
                          fmt_note)
        sheet.set_row(2, 40)
    else:
        for index, conflict in enumerate(bundle.conflicts):
            row = 2 + index
            values = [conflict.conflict_id, conflict.month, conflict.qual_id, conflict.region_a,
                      conflict.sign_a, conflict.region_b, conflict.sign_b, conflict.trigger_event,
                      conflict.resolution,
                      "待核（pending_review）" if conflict.release_status == "pending_review" else conflict.release_status,
                      conflict.action]
            for col, value in enumerate(values):
                sheet.write(row, col, value, fmt_conflict_row if col in (8, 9, 10) else fmt_audit)
            sheet.set_row(row, 56)
    sheet.freeze_panes(2, 0)


def _write_previous_version(workbook, bundle, fmt_title, fmt_header, fmt_cell, fmt_cell_center,
                            fmt_num, fmt_pct, fmt_pct_text, fmt_note, status_formats):
    sheet = workbook.add_worksheet("前版留存_R2M")
    for col, width in enumerate([13, 18, 14, 12, 12, 12, 40]):
        sheet.set_column(col, col, width)
    previous = bundle.previous or {}
    sheet.merge_range(0, 0, 0, 6, f"前版只读留存：{previous.get('release_id', REL_R2_MOVE)}", fmt_title)
    sheet.merge_range(1, 0, 1, 6,
                      "R3 待核不覆盖前版；R2-MOVE 工作簿与离线缓存另存于 "
                      "releases/R3-pending/previous/ 与 releases/R2-move/，可按发行直接对账。",
                      fmt_note)
    headers = ["业务月", "状态", "分母", "分子", "分数", "达成率", "快照来源"]
    for col, header in enumerate(headers):
        sheet.write(3, col, header, fmt_header)
    stats = previous.get("stats", {}).get("months", [])
    for index, stat in enumerate(stats):
        row = 4 + index
        status = stat.get("status", "achieved")
        rate_value = stat.get("rate_value")
        sheet.write(row, 0, stat.get("month", ""), fmt_cell_center)
        sheet.write(row, 1, SHORT_STATUS.get(status, status), status_formats.get(status, fmt_cell_center))
        sheet.write(row, 2, stat.get("denominator", 0), fmt_num)
        sheet.write(row, 3, stat.get("numerator", 0), fmt_num)
        sheet.write(row, 4, stat.get("rate_text", ""), fmt_pct_text)
        if rate_value is None:
            sheet.write(row, 5, stat.get("rate_text", ""), status_formats.get(status, fmt_cell_center))
        else:
            sheet.write_number(row, 5, float(rate_value), fmt_pct)
        sheet.write(row, 6, previous.get("cache_file", "cache_R2-move.json"), fmt_cell)
    sheet.freeze_panes(4, 0)
