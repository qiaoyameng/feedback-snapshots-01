"""把 BuildResult 渲染为核对人员可直接重开的真实账册文件。

输出格式：UTF-8-BOM CSV（Excel 直接打开不乱码）、JSON、标准 .xlsx
（仅用标准库 zipfile 生成，openpyxl/Excel 均可重开）、单文件可切换 HTML，
以及 Markdown 对账说明与 BUILD_MANIFEST（含来源与指纹）。
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import os
import zipfile
from datetime import datetime
from typing import Any, Iterable, Optional

from .model import BuildResult, Ledger, canonical_json


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_csv(path: str, fieldnames: list[str], rows: Iterable[dict[str, Any]]) -> int:
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        count = 0
        for row in rows:
            flat = {}
            for key in fieldnames:
                value = row.get(key, "")
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False, default=str)
                elif isinstance(value, datetime):
                    value = value.isoformat(sep=" ")
                flat[key] = value
            writer.writerow(flat)
            count += 1
    return count


def write_json(path: str, payload: Any) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")


def _column_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _xml_escape(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def write_xlsx(path: str, sheets: list[tuple[str, list[str], list[list[Any]]]]) -> None:
    """生成最小但合法的 .xlsx；表头加粗，数字写为数值单元格。"""
    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ]
    for index in range(1, len(sheets) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )

    sheet_entries = []
    workbook_sheets = []
    workbook_rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
    ]
    for index, (title, _headers, _rows) in enumerate(sheets, start=1):
        safe_title = (title or f"Sheet{index}")[:31].replace("/", "_").replace("\\", "_").replace("?", "？").replace("*", "＊").replace("[", "（").replace("]", "）")
        workbook_sheets.append(f'<sheet name="{_xml_escape(safe_title)}" sheetId="{index}" r:id="rIdSheet{index}"/>')
        workbook_rels.append(
            f'<Relationship Id="rIdSheet{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{index}.xml"/>'
        )
        sheet_entries.append(index)
    workbook_rels.append("</Relationships>")

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(workbook_sheets)}</sheets></workbook>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        "</styleSheet>"
    )
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f'<dc:creator>claims_archive</dc:creator><dcterms:created xsi:type="dcterms:W3CDTF">{datetime.now().isoformat()}</dcterms:created>'
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>claims_archive</Application></Properties>"
    )

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "".join(content_types))
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", "".join(workbook_rels))
        archive.writestr("xl/styles.xml", styles_xml)
        archive.writestr("docProps/core.xml", core_xml)
        archive.writestr("docProps/app.xml", app_xml)
        for index, (title, headers, rows) in enumerate(sheets, start=1):
            archive.writestr(f"xl/worksheets/sheet{index}.xml", _sheet_xml(headers, rows))


def _sheet_xml(headers: list[str], rows: list[list[Any]]) -> str:
    output = io.StringIO()
    output.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    output.write('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    output.write("<sheetData>")
    all_rows = [headers, *rows]
    for row_index, row in enumerate(all_rows, start=1):
        output.write(f'<row r="{row_index}">')
        for col_index, value in enumerate(row):
            reference = f"{_column_letter(col_index)}{row_index}"
            if row_index == 1:
                output.write(
                    f'<c r="{reference}" t="inlineStr" s="1"><is><t xml:space="preserve">'
                    f"{_xml_escape(value)}</t></is></c>"
                )
            elif isinstance(value, bool):
                output.write(f'<c r="{reference}" t="b"><v>{1 if value else 0}</v></c>')
            elif isinstance(value, (int, float)) and not isinstance(value, str):
                output.write(f'<c r="{reference}"><v>{value}</v></c>')
            elif value is None or value == "":
                continue
            else:
                output.write(
                    f'<c r="{reference}" t="inlineStr"><is><t xml:space="preserve">'
                    f"{_xml_escape(value)}</t></is></c>"
                )
        output.write("</row>")
    output.write("</sheetData></worksheet>")
    return output.getvalue()


LEDGER_CSV_FIELDS = [
    "ledger", "page_id", "sheet_name", "row_number", "locator",
    "doc_name", "doc_no", "account", "amount", "state",
    "hidden_at_seal", "hidden_current", "basis", "note",
]

BRIDGE_CSV_FIELDS = [
    "stage", "page_id", "sheet_name", "row_number", "locator",
    "doc_no", "doc_name", "amount", "delta_from_prev", "explanation", "event_keys",
]

IMPACT_CSV_FIELDS = [
    "seq", "page_id", "sheet_name", "row_number", "locator", "doc_no",
    "business_time", "change_type", "amount_delta", "before_amount", "after_amount",
    "receipt_no", "detail",
]

INVARIANT_CSV_FIELDS = ["page_id", "sheet_name", "account", "confirmed_receipt_count",
                        "ledger_present", "unchanged_by_corrections", "detail"]

CURVE_CSV_FIELDS = ["business_time", "received_at", "page_id", "sheet_name", "row_number",
                    "locator", "doc_no", "kind", "delta", "full_withdraw", "source",
                    "receipt_no", "signer", "reason", "basis", "flagged_impact"]


def ledger_table_rows(ledger: Ledger) -> list[dict[str, Any]]:
    return [row.to_dict() for row in ledger.rows]


def ledger_xlsx_sheet(ledger: Ledger, include_events: bool = False) -> tuple[str, list[str], list[list[Any]]]:
    headers = ["账册", "页标识", "原页签", "原行号", "原页!行定位", "单据名称", "单据编号", "收款账号",
               "余额金额(元)", "状态", "封存时打印隐藏", "当前打印隐藏", "签字/纳入依据", "说明"]
    rows = []
    for row in ledger.rows:
        rows.append([
            ledger.name, row.page_id, row.sheet_name, row.row_number, row.locator,
            row.doc_name, row.doc_no, row.account, row.amount, row.state,
            {True: "隐藏", False: "可见", None: ""}[row.hidden_at_seal],
            {True: "隐藏", False: "可见", None: ""}[row.hidden_current],
            row.basis, row.note,
        ])
    rows.append(["合计", "", "", "", "", "", "", "", ledger.total_amount, "", "", "",
                 f"按页合计：{json.dumps(ledger.totals_by_page, ensure_ascii=False)}", ""])
    return ledger.name[:31], headers, rows


def write_xls_ledger(path: str, ledger: Ledger) -> str:
    """用 xlwt 写出原生 BIFF .xls 账册（仅在环境提供 xlwt 时调用）。"""
    import xlwt

    _title, headers, rows = ledger_xlsx_sheet(ledger)
    workbook = xlwt.Workbook(encoding="utf-8")
    worksheet = workbook.add_sheet(ledger.name[:31], cell_overwrite_ok=True)
    header_style = xlwt.easyxf("font: bold on; pattern: pattern solid, fore_colour gray25;")
    for colx, header in enumerate(headers):
        worksheet.write(0, colx, header, header_style)
    for row_index, row in enumerate(rows, start=1):
        for colx, value in enumerate(row):
            if isinstance(value, bool):
                worksheet.write(row_index, colx, int(value))
            elif isinstance(value, (int, float)):
                worksheet.write(row_index, colx, float(value))
            elif value is None:
                continue
            else:
                worksheet.write(row_index, colx, str(value))
    widths = (16, 8, 10, 8, 18, 24, 20, 20, 14, 12, 12, 12, 60, 46)
    for colx, width in enumerate(widths[: len(headers)]):
        worksheet.col(colx).width = 256 * width
    worksheet.set_panes_frozen(True)
    worksheet.set_horz_split_pos(1)
    workbook.save(path)
    return path


def _md_cell(value: Any) -> str:
    return str("" if value is None else value).replace("|", "／").replace("\n", " ").strip()


def write_markdown_reports(result: BuildResult, outdir: str, source_meta: dict[str, Any]) -> list[str]:
    written: list[str] = []
    bridge_md = os.path.join(outdir, "两期余额对账说明.md")
    lines = [
        "# 两期余额逐条对账说明",
        "",
        f"- 封存时点 T0：`{result.sealed.as_of.isoformat(sep=' ')}`（封存账只接纳 `received_at <= T0` 的凭据）",
        f"- 补发账当前时点：`{result.supplement.as_of.isoformat(sep=' ')}`",
        f"- 批次时点：`{result.supplement_batch.as_of.isoformat(sep=' ')}`" if result.supplement_batch else "",
        f"- 封存账合计：**{result.sealed.total_amount:,.2f}** 元；"
        f"按业务时点重算封存日合计：**{result.recomputed_seal_total:,.2f}** 元；"
        f"补发账当前合计：**{result.supplement.total_amount:,.2f}** 元",
        "",
        "## 分阶段逐条桥接",
        "",
        "| 阶段 | 定位 | 单据号 | 本阶段余额 | 较上阶段变动 | 解释 |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for row in result.bridge:
        stage_short = row.stage.split("|", 1)[-1]
        lines.append(
            f"| {_md_cell(stage_short)} | {_md_cell(row.locator)} | {_md_cell(row.doc_no)} | "
            f"{row.amount:,.2f} | {row.delta_from_prev:+,.2f} | {_md_cell(row.explanation)} |"
        )
    lines += ["", "## 影响清单（仅甲的业务时点）", "",
              "| # | 业务时点 | 定位 | 类型 | 变动额 | 变动前 | 变动后 | 回执 | 说明 |",
              "| ---: | --- | --- | --- | ---: | ---: | ---: | --- | --- |"]
    for item in result.impact:
        lines.append(
            f"| {item.seq} | {item.business_time.isoformat(sep=' ')} | {_md_cell(item.locator)} | "
            f"{_md_cell(item.change_type)} | {item.amount_delta:+,.2f} | {item.before_amount:,.2f} | "
            f"{item.after_amount:,.2f} | {_md_cell(item.receipt_no)} | {_md_cell(item.detail)} |"
        )
    lines += ["", "## 页面不变量（乙保持）", "",
              "| 页 | 页签 | 账号 | 已确认收件次数 | 更正后仍在账 | 未受甲更正影响 | 说明 |",
              "| --- | --- | --- | ---: | --- | --- | --- |"]
    for invariant in result.invariants:
        lines.append(
            f"| {_md_cell(invariant.page_id)} | {_md_cell(invariant.sheet_name)} | {_md_cell(invariant.account)} | "
            f"{invariant.confirmed_receipt_count} | {'是' if invariant.ledger_present else '否'} | "
            f"{'是' if invariant.unchanged_by_corrections else '否'} | {_md_cell(invariant.detail)} |"
        )
    lines += ["", "## 校验信息", ""]
    for message in result.validation:
        lines.append(f"- {message}")
    lines += ["", "## 来源", ""]
    for key, value in source_meta.items():
        lines.append(f"- {key}: `{value}`")
    with open(bridge_md, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    written.append(bridge_md)
    return written


def write_html_switcher(result: BuildResult, outdir: str) -> str:
    payload = result.to_dict()
    data_json = json.dumps(payload, ensure_ascii=False, default=str)
    data_json = data_json.replace("</", "<\\/")
    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>理赔双账核对台 · 封存账 / 补发账切换</title>
<style>
:root {{ --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb; --brand:#1d4ed8; --ok:#047857; --warn:#b45309; --bad:#b91c1c; --bg:#f8fafc; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",Segoe UI,sans-serif; color:var(--ink); background:var(--bg); }}
header {{ background:#0f172a; color:#fff; padding:18px 28px; }}
header h1 {{ margin:0 0 6px; font-size:20px; }}
header .meta {{ color:#cbd5e1; font-size:13px; }}
nav {{ position:sticky; top:0; z-index:5; display:flex; flex-wrap:wrap; gap:8px; padding:12px 28px; background:#fff; border-bottom:1px solid var(--line); }}
nav button {{ border:1px solid var(--line); background:#fff; color:var(--ink); padding:8px 16px; border-radius:999px; font-size:14px; cursor:pointer; }}
nav button.active {{ background:var(--brand); border-color:var(--brand); color:#fff; }}
main {{ padding:22px 28px 60px; max-width:1500px; margin:0 auto; }}
.view {{ display:none; }} .view.active {{ display:block; }}
.cards {{ display:flex; flex-wrap:wrap; gap:14px; margin-bottom:18px; }}
.card {{ background:#fff; border:1px solid var(--line); border-radius:12px; padding:14px 18px; min-width:200px; }}
.card .label {{ color:var(--muted); font-size:12px; }}
.card .value {{ font-size:24px; font-weight:700; margin-top:4px; }}
table {{ border-collapse:collapse; width:100%; background:#fff; font-size:13px; }}
th, td {{ border:1px solid var(--line); padding:7px 9px; text-align:left; vertical-align:top; }}
th {{ background:#f1f5f9; position:sticky; top:57px; }}
td.num, th.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
.tag {{ display:inline-block; padding:1px 8px; border-radius:999px; font-size:12px; }}
.tag.effective {{ background:#d1fae5; color:var(--ok); }}
.tag.withdrawn {{ background:#fef3c7; color:var(--warn); }}
.tag.removed {{ background:#fee2e2; color:var(--bad); }}
.tag.unsigned {{ background:#e5e7eb; color:var(--muted); }}
.hidden-yes {{ color:var(--warn); font-weight:600; }}
.note {{ color:var(--muted); font-size:12px; margin-top:4px; }}
.section-title {{ font-size:16px; margin:22px 0 10px; }}
.warnbox {{ background:#fffbeb; border:1px solid #fde68a; border-radius:10px; padding:10px 14px; margin:10px 0; font-size:13px; }}
code {{ background:#f1f5f9; padding:1px 5px; border-radius:4px; }}
</style>
</head>
<body>
<header>
  <h1>理赔 XLS 双账核对台</h1>
  <div class="meta">封存账冻结 T0 当时凭据与原归属 ｜ 补发账纳入有效补签并定位原页行 ｜ 归档按签批生效业务时点排序</div>
</header>
<nav>
  <button data-view="sealed" class="active">封存账</button>
  <button data-view="supplement">补发账（当前）</button>
  <button data-view="batch">补发账（批次时点）</button>
  <button data-view="bridge">两期对账</button>
  <button data-view="impact">影响清单</button>
  <button data-view="invariants">乙页不变量</button>
  <button data-view="curve">生效曲线归档</button>
</nav>
<main>
  <section id="sealed" class="view active"></section>
  <section id="supplement" class="view"></section>
  <section id="batch" class="view"></section>
  <section id="bridge" class="view"></section>
  <section id="impact" class="view"></section>
  <section id="invariants" class="view"></section>
  <section id="curve" class="view"></section>
</main>
<script id="ledger-data" type="application/json">{data_json}</script>
<script>
const DATA = JSON.parse(document.getElementById('ledger-data').textContent);
const money = v => (Number(v) || 0).toLocaleString('zh-CN', {{minimumFractionDigits:2, maximumFractionDigits:2}});
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
function tag(state) {{
  const map = {{effective:['effective','有效计入'], withdrawn:['withdrawn','撤回未生效'], removed:['removed','已移除'], unsigned:['unsigned','无有效签']}};
  const [cls, label] = map[state] || ['unsigned', state || ''];
  return `<span class="tag ${{cls}}">${{esc(label)}}</span>`;
}}
function hiddenCell(v) {{ return v === true ? '<span class="hidden-yes">打印隐藏</span>' : (v === false ? '可见' : '—'); }}
function ledgerCards(ledger, extra) {{
  return `<div class="cards">
    <div class="card"><div class="label">账册时点</div><div class="value" style="font-size:15px">${{esc(ledger.as_of.replace('T',' '))}}</div></div>
    <div class="card"><div class="label">余额合计（元）</div><div class="value">${{money(ledger.total_amount)}}</div></div>
    ${{Object.entries(ledger.totals_by_page).map(([p,v]) => `<div class="card"><div class="label">页 ${{esc(p)}}</div><div class="value">${{money(v)}}</div></div>`).join('')}}
    ${{extra || ''}}
  </div>`;
}}
function ledgerTable(ledger) {{
  const rows = ledger.rows.map(r => `<tr>
    <td>${{esc(r.locator)}}<div class="note">${{esc(r.sheet_name)}}</div></td>
    <td>${{esc(r.doc_name)}}<div class="note">${{esc(r.doc_no)}}｜账号 ${{esc(r.account)}}</div></td>
    <td class="num">${{r.state==='effective' ? money(r.amount) : '0.00'}}</td>
    <td>${{tag(r.state)}}</td>
    <td>${{hiddenCell(r.hidden_at_seal)}}</td>
    <td>${{hiddenCell(r.hidden_current)}}</td>
    <td>${{esc(r.basis)}}<div class="note">${{esc(r.note)}}</div></td>
  </tr>`).join('');
  return ledgerCards(ledger) + `<table><thead><tr><th>原页/行定位</th><th>单据（同名同号分列）</th><th class="num">金额</th><th>状态</th><th>封存时打印</th><th>当前打印</th><th>签字/纳入依据与说明</th></tr></thead><tbody>${{rows}}</tbody></table>`;
}}
function renderSealed() {{ document.getElementById('sealed').innerHTML = ledgerTable(DATA.sealed) + `<div class="warnbox">封存账冻结在 ${{esc(DATA.sealed.as_of.replace('T',' '))}}：仅使用当时已收到的凭据；甲页打印隐藏但有效签的行照常计入，未隐藏但临时撤回的行余额为 0。</div>`; }}
function renderSupplement() {{ document.getElementById('supplement').innerHTML = ledgerTable(DATA.supplement) + `<div class="warnbox">补发账纳入本次有效补签；甲页第 2 行的单因次日撤回已在当前时点移除（金额 0、状态“已移除”，曲线与对账保留）；乙页同名同号行独立成曲线，账号与收件次数不变。重复发送同一补签按业务幂等键只计一条（去重 ${{DATA.ingestion.duplicates_ignored}} 条）。</div>`; }}
function renderBatch() {{ document.getElementById('batch').innerHTML = DATA.supplement_batch ? ledgerTable(DATA.supplement_batch) : '<p>无批次时点快照。</p>'; }}
function renderBridge() {{
  const rows = DATA.bridge.map(r => `<tr><td>${{esc(r.stage.split('|').pop())}}</td><td>${{esc(r.locator)}}</td><td>${{esc(r.doc_no)}}</td><td class="num">${{money(r.amount)}}</td><td class="num" style="color:${{r.delta_from_prev<0?'var(--bad)':(r.delta_from_prev>0?'var(--ok)':'inherit')}}">${{r.delta_from_prev>=0?'+':''}}${{money(r.delta_from_prev)}}</td><td>${{esc(r.explanation)}}</td></tr>`).join('');
  document.getElementById('bridge').innerHTML = `<table><thead><tr><th>阶段</th><th>定位</th><th>单据号</th><th class="num">余额</th><th class="num">变动</th><th>逐条解释</th></tr></thead><tbody>${{rows}}</tbody></table>`;
}}
function renderImpact() {{
  const rows = DATA.impact.map(i => `<tr><td>${{i.seq}}</td><td>${{esc(i.business_time.replace('T',' '))}}</td><td>${{esc(i.locator)}}</td><td>${{esc(i.change_type)}}</td><td class="num">${{i.amount_delta>=0?'+':''}}${{money(i.amount_delta)}}</td><td class="num">${{money(i.before_amount)}}</td><td class="num">${{money(i.after_amount)}}</td><td>${{esc(i.receipt_no)}}</td><td>${{esc(i.detail)}}</td></tr>`).join('');
  document.getElementById('impact').innerHTML = `<table><thead><tr><th>#</th><th>业务生效时点</th><th>甲页定位</th><th>类型</th><th class="num">变动额</th><th class="num">变动前</th><th class="num">变动后</th><th>回执</th><th>说明</th></tr></thead><tbody>${{rows}}</tbody></table>`;
}}
function renderInvariants() {{
  const rows = DATA.invariants.map(i => `<tr><td>${{esc(i.page_id)}} / ${{esc(i.sheet_name)}}</td><td>${{esc(i.account)}}</td><td class="num">${{i.confirmed_receipt_count}}</td><td>${{i.ledger_present?'在账':'缺失'}}</td><td>${{i.unchanged_by_corrections?'<span class="tag effective">保持</span>':'<span class="tag removed">受影响</span>'}}</td><td>${{esc(i.detail)}}</td></tr>`).join('');
  document.getElementById('invariants').innerHTML = `<table><thead><tr><th>页</th><th>账号</th><th class="num">已确认收件次数</th><th>账册存在</th><th>隔离结论</th><th>说明</th></tr></thead><tbody>${{rows}}</tbody></table>`;
}}
function renderCurve() {{
  const rows = DATA.curve.map(c => `<tr><td>${{esc(c.business_time.replace('T',' '))}}</td><td>${{esc(c.received_at.replace('T',' '))}}</td><td>${{esc(c.locator)}}</td><td>${{esc(c.kind)}}</td><td class="num">${{c.delta>=0?'+':''}}${{money(c.delta)}}</td><td>${{esc(c.receipt_no)}}</td><td>${{esc(c.basis)}}</td></tr>`).join('');
  document.getElementById('curve').innerHTML = `<table><thead><tr><th>业务生效时点（归档排序）</th><th>收件时点</th><th>定位</th><th>事件</th><th class="num">余额变动</th><th>回执</th><th>依据</th></tr></thead><tbody>${{rows}}</tbody></table>`;
}}
const renderers = {{sealed:renderSealed, supplement:renderSupplement, batch:renderBatch, bridge:renderBridge, impact:renderImpact, invariants:renderInvariants, curve:renderCurve}};
document.querySelectorAll('nav button').forEach(btn => btn.addEventListener('click', () => {{
  document.querySelectorAll('nav button').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById(btn.dataset.view).classList.add('active');
  renderers[btn.dataset.view]();
}}));
renderSealed();
</script>
</body>
</html>
"""
    path = os.path.join(outdir, "账册切换核对台.html")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(html_doc)
    return path


def render_all(result: BuildResult, outdir: str, source_meta: dict[str, Any]) -> dict[str, Any]:
    os.makedirs(outdir, exist_ok=True)
    written: dict[str, str] = {}

    sealed_rows = ledger_table_rows(result.sealed)
    supplement_rows = ledger_table_rows(result.supplement)
    batch_rows = ledger_table_rows(result.supplement_batch) if result.supplement_batch else []

    outputs = {
        "封存账.csv": (LEDGER_CSV_FIELDS, sealed_rows),
        "补发账.csv": (LEDGER_CSV_FIELDS, supplement_rows),
        "补发账_批次时点.csv": (LEDGER_CSV_FIELDS, batch_rows),
        "两期余额对账.csv": (BRIDGE_CSV_FIELDS, [row.to_dict() for row in result.bridge]),
        "影响清单.csv": (IMPACT_CSV_FIELDS, [item.to_dict() for item in result.impact]),
        "乙页不变量.csv": (INVARIANT_CSV_FIELDS, [item.to_dict() for item in result.invariants]),
        "签批生效曲线.csv": (CURVE_CSV_FIELDS, result.curve),
    }
    for filename, (fields, rows) in outputs.items():
        path = os.path.join(outdir, filename)
        write_csv(path, fields, rows)
        written[filename] = path

    json_outputs = {
        "封存账.json": (os.path.join(outdir, "封存账.json"), result.sealed.to_dict()),
        "补发账.json": (os.path.join(outdir, "补发账.json"), result.supplement.to_dict()),
        "双账重建结果.json": (os.path.join(outdir, "双账重建结果.json"), result.to_dict()),
    }
    for filename, (path, payload) in json_outputs.items():
        write_json(path, payload)
        written[filename] = path

    xlsx_sealed = os.path.join(outdir, "封存账.xlsx")
    xlsx_supplement = os.path.join(outdir, "补发账.xlsx")
    write_xlsx(xlsx_sealed, [ledger_xlsx_sheet(result.sealed)])
    write_xlsx(xlsx_supplement, [ledger_xlsx_sheet(result.supplement)])
    written["封存账.xlsx"] = xlsx_sealed
    written["补发账.xlsx"] = xlsx_supplement
    try:
        written["封存账.xls"] = write_xls_ledger(os.path.join(outdir, "封存账.xls"), result.sealed)
        written["补发账.xls"] = write_xls_ledger(os.path.join(outdir, "补发账.xls"), result.supplement)
    except ImportError:
        pass
    combined_sheets = [
        ledger_xlsx_sheet(result.sealed),
        ledger_xlsx_sheet(result.supplement),
    ]
    if result.supplement_batch:
        combined_sheets.append(ledger_xlsx_sheet(result.supplement_batch))
    combined_sheets.append((
        "两期对账", BRIDGE_CSV_FIELDS,
        [[row.stage, row.page_id, row.sheet_name, row.row_number, row.locator, row.doc_no,
          row.doc_name, row.amount, row.delta_from_prev, row.explanation,
          json.dumps(row.event_keys, ensure_ascii=False)] for row in result.bridge],
    ))
    combined_sheets.append((
        "影响清单", IMPACT_CSV_FIELDS,
        [[item.seq, item.page_id, item.sheet_name, item.row_number, item.locator, item.doc_no,
          item.business_time.isoformat(sep=" "), item.change_type, item.amount_delta,
          item.before_amount, item.after_amount, item.receipt_no, item.detail] for item in result.impact],
    ))
    combined_sheets.append((
        "乙页不变量", INVARIANT_CSV_FIELDS,
        [[item.page_id, item.sheet_name, item.account, item.confirmed_receipt_count,
          item.ledger_present, item.unchanged_by_corrections, item.detail] for item in result.invariants],
    ))
    combined_sheets.append((
        "生效曲线归档", CURVE_CSV_FIELDS,
        [[c.get(field, "") for field in CURVE_CSV_FIELDS] for c in result.curve],
    ))
    write_xlsx(os.path.join(outdir, "账册切换_封存与补发.xlsx"), combined_sheets)
    written["账册切换_封存与补发.xlsx"] = os.path.join(outdir, "账册切换_封存与补发.xlsx")

    md_paths = write_markdown_reports(result, outdir, source_meta)
    for path in md_paths:
        written[os.path.basename(path)] = path
    written["账册切换核对台.html"] = write_html_switcher(result, outdir)

    fingerprint = hashlib.sha256(canonical_json(result.to_dict()).encode("utf-8")).hexdigest()
    manifest = {
        "generated_at": datetime.now().isoformat(sep=" "),
        "tool": "claims_archive",
        "version": "1.0.0",
        "source_meta": source_meta,
        "ledger_fingerprint_sha256": fingerprint,
        "ingestion": result.ingestion,
        "validation": result.validation,
        "totals": {
            "sealed": result.sealed.total_amount,
            "recomputed_seal": result.recomputed_seal_total,
            "supplement_current": result.supplement.total_amount,
            "supplement_batch": result.supplement_batch.total_amount if result.supplement_batch else None,
        },
        "files": {name: {"path": path, "sha256": sha256_file(path)} for name, path in written.items()},
    }
    manifest_path = os.path.join(outdir, "BUILD_MANIFEST.json")
    write_json(manifest_path, manifest)
    written["BUILD_MANIFEST.json"] = manifest_path
    return {"written": written, "manifest": manifest, "fingerprint": fingerprint}
