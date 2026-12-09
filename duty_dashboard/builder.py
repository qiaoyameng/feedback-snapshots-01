"""Build the duty-dashboard workbooks with XlsxWriter.

Each build is a frozen issuance scope: every chart range, saved aggregate
value and click-through target is derived from the same explicit
``scope_members`` set in the :class:`~duty_dashboard.store.DashboardStore`.

Navigation is primary-key driven:

* dashboard value cells link to evidence blocks whose title carries an
  ``EV|issuance|station_id|date|scope`` key;
* region-map markers link to the per-station evidence block and display
  the stable ``station_id`` (so two stations sharing a display name can
  never be confused);
* the station registry defines workbook names ``STN_<station_id>`` and
  links each key to its evidence block;
* chart series names include the ``station_id`` and chart ranges point at
  the typed numeric matrix on ``看板数据``.

Inserting a comparison date column or reordering stations only changes
the keyed layout profile; no link or range is computed from a display name
or a positional index.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import xlsxwriter
from xlsxwriter.utility import xl_rowcol_to_cell

from .model import (
    SCOPE_ALL,
    SCOPE_END,
    SCOPE_LABELS,
    SCOPE_MORNING,
    SCOPE_STATION,
    LayoutProfile,
    evidence_key,
    format_quantity,
    full_date_label,
    short_date_label,
    weekday_cn,
    defined_name_token,
)
from .store import DashboardStore

SHEET_COVER = "封面"
SHEET_STATIONS = "站点名册"
SHEET_TICKETS = "原票台账"
SHEET_BATCHES = "来源批次"
SHEET_EVIDENCE = "证据回查"
SHEET_DATA = "看板数据"
SHEET_DASH = "值班看板"
SHEET_MAP = "区域图"

SHEET_ORDER = [
    SHEET_COVER,
    SHEET_STATIONS,
    SHEET_TICKETS,
    SHEET_BATCHES,
    SHEET_EVIDENCE,
    SHEET_DATA,
    SHEET_DASH,
    SHEET_MAP,
]

SERIES_COLORS = ["#C00000", "#1F6FC0", "#548235", "#BF8F00", "#7030A0", "#0E8A8A"]
REGION_PANEL_COLORS = {
    "#DCE6F1": "#1F3864",
    "#E2EFDA": "#375623",
    "#FCE4D6": "#833C00",
    "#FFF2CC": "#7F6000",
}


@dataclass
class BuildResult:
    path: str
    issuance_id: str
    layout_id: str
    links: list[dict[str, Any]] = field(default_factory=list)
    anchors: dict[str, str] = field(default_factory=dict)
    ticket_anchors: dict[str, str] = field(default_factory=dict)
    geometry: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)


class BuildContext:
    def __init__(self, wb, store: DashboardStore, issuance_id: str,
                 profile: LayoutProfile, path: str):
        self.wb = wb
        self.store = store
        self.issuance_id = issuance_id
        self.iss = store.issuance(issuance_id)
        self.profile = profile
        self.path = path
        self.sheets = {name: wb.add_worksheet(name) for name in SHEET_ORDER}
        self.anchors: dict[str, str] = {}
        self.ticket_anchors: dict[str, str] = {}
        self.links: list[dict[str, Any]] = []
        self.geometry: dict[str, Any] = {}
        self.formats = self._make_formats()

    def _make_formats(self) -> dict[str, Any]:
        wb = self.wb
        f = {}
        f["title"] = wb.add_format({
            "bold": True, "font_size": 18, "font_color": "#1F3864"})
        f["subtitle"] = wb.add_format({
            "font_size": 10, "font_color": "#595959", "italic": True})
        f["section"] = wb.add_format({
            "bold": True, "font_size": 13, "font_color": "#FFFFFF",
            "bg_color": "#1F3864", "border": 1, "align": "left",
            "valign": "vcenter"})
        f["key"] = wb.add_format({
            "bold": True, "bg_color": "#F2F2F2", "border": 1,
            "valign": "vcenter", "text_wrap": True})
        f["value"] = wb.add_format({"border": 1, "valign": "vcenter",
                                    "text_wrap": True})
        f["value_mono"] = wb.add_format({
            "border": 1, "valign": "vcenter", "font_name": "Menlo",
            "font_size": 9})
        f["header"] = wb.add_format({
            "bold": True, "font_color": "#FFFFFF", "bg_color": "#2F5496",
            "border": 1, "align": "center", "valign": "vcenter",
            "text_wrap": True, "font_size": 10})
        f["iso_header"] = wb.add_format({
            "font_color": "#808080", "font_size": 8, "border": 1,
            "align": "center", "valign": "vcenter"})
        f["grid_name"] = wb.add_format({
            "bold": True, "border": 1, "align": "center", "valign": "vcenter",
            "bg_color": "#EAF1FB", "font_size": 12})
        f["grid_key"] = wb.add_format({
            "border": 1, "align": "center", "valign": "vcenter",
            "font_name": "Menlo", "font_size": 9, "font_color": "#404040"})
        f["grid_date"] = wb.add_format({
            "bold": True, "border": 1, "align": "center", "valign": "vcenter",
            "text_wrap": True, "bg_color": "#D9E2F3", "font_size": 10})
        f["grid_iso"] = f["iso_header"]
        f["link_value"] = wb.add_format({
            "bold": True, "font_size": 13, "font_color": "#0563C1",
            "underline": 1, "border": 2, "align": "center",
            "valign": "vcenter", "bg_color": "#FFFFFF"})
        f["link_text"] = wb.add_format({
            "font_color": "#0563C1", "underline": 1, "border": 1,
            "valign": "vcenter", "text_wrap": True, "font_size": 9})
        f["ticket_link"] = wb.add_format({
            "font_color": "#0563C1", "underline": 1, "border": 1,
            "font_name": "Menlo", "font_size": 9, "valign": "vcenter"})
        f["num"] = wb.add_format({"num_format": "0", "border": 1,
                                  "align": "center", "valign": "vcenter"})
        f["num_bold"] = wb.add_format({"num_format": "0", "border": 1,
                                       "align": "center", "bold": True})
        f["blank_cell"] = wb.add_format({"border": 1, "align": "center"})
        f["ev_title"] = wb.add_format({
            "bold": True, "font_color": "#FFFFFF", "bg_color": "#2F5496",
            "border": 1, "valign": "vcenter", "text_wrap": True,
            "font_size": 10})
        f["ev_info_key"] = wb.add_format({
            "bold": True, "bg_color": "#EAF1FB", "border": 1,
            "font_size": 9, "valign": "vcenter", "align": "center",
            "text_wrap": True})
        f["ev_info_val"] = wb.add_format({
            "border": 1, "font_size": 9, "valign": "vcenter",
            "text_wrap": True})
        f["ev_note"] = wb.add_format({
            "italic": True, "font_color": "#7F6000", "bg_color": "#FFF2CC",
            "border": 1, "font_size": 9, "text_wrap": True,
            "valign": "vcenter"})
        f["map_title"] = wb.add_format({
            "bold": True, "font_size": 16, "font_color": "#1F3864"})
        f["map_line"] = wb.add_format({"font_size": 10, "font_color": "#595959"})
        f["region_title"] = wb.add_format({
            "bold": True, "font_size": 13, "font_color": "#FFFFFF",
            "border": 1, "align": "left", "valign": "vcenter"})
        f["legend_key"] = wb.add_format({"bold": True, "font_size": 10})
        f["registry_header"] = wb.add_format({
            "bold": True, "bg_color": "#404040", "font_color": "#FFFFFF",
            "border": 1, "font_size": 9, "align": "center",
            "valign": "vcenter", "text_wrap": True})
        f["registry_cell"] = wb.add_format({
            "border": 1, "font_name": "Menlo", "font_size": 8,
            "valign": "vcenter", "text_wrap": True})
        f["nav_link"] = wb.add_format({
            "font_color": "#0563C1", "underline": 1, "font_size": 11,
            "bold": True})
        f["note"] = wb.add_format({"font_size": 9, "font_color": "#595959",
                                   "text_wrap": True})
        f["history_title"] = wb.add_format({
            "bold": True, "font_size": 12, "font_color": "#833C00",
            "bg_color": "#FCE4D6", "border": 1, "valign": "vcenter"})
        f["dup_bad"] = wb.add_format({
            "border": 1, "font_size": 9, "font_color": "#833C00",
            "text_wrap": True, "valign": "vcenter"})
        f["dup_ok"] = wb.add_format({
            "border": 1, "font_size": 9, "font_color": "#375623",
            "text_wrap": True, "valign": "vcenter"})
        return f

    def add_link(self, sheet: str, row: int, col: int, location: str,
                 key: Optional[str], station_id: Optional[str],
                 business_date: Optional[str], scope: Optional[str],
                 kind: str, display: str) -> None:
        self.links.append({
            "sheet": sheet,
            "ref": xl_rowcol_to_cell(row, col),
            "row": row + 1,
            "col": col + 1,
            "target_location": location,
            "evidence_key": key,
            "station_id": station_id,
            "business_date": business_date,
            "scope": scope,
            "kind": kind,
            "display": display,
        })

    def internal_url(self, anchor_location: str) -> str:
        return f"internal:{anchor_location}"


def display_station_ids(ctx: BuildContext) -> list[str]:
    covered = set(ctx.store.covered_station_ids(ctx.issuance_id))
    ordered: list[str] = []
    if ctx.profile.station_order:
        ordered = [sid for sid in ctx.profile.station_order if sid in covered]
    for sid in ctx.store.covered_station_ids(ctx.issuance_id):
        if sid not in ordered:
            ordered.append(sid)
    return ordered


def region_order_for(ctx: BuildContext, station_ids: list[str]) -> list[str]:
    regions: list[str] = []
    for sid in station_ids:
        rid = ctx.store.station(sid)["region_id"]
        if rid not in regions:
            regions.append(rid)
    return regions


def scope_batch_ids(ctx: BuildContext) -> list[str]:
    """Batches that are provenance of this issuance's scope tickets.

    Includes replacement batches linked through ``batch_tickets`` only when
    the replacement export had arrived by the issuance time (a frozen V1/V2
    book must not show a batch created later).  Batches used only by other
    issuance scopes (e.g. the Monday comparison batch) stay out.
    """
    issuance_time = ctx.iss["issued_at"]
    ticket_rows = ctx.store.tickets_in_scope(ctx.issuance_id)
    ticket_ids = [t["ticket_id"] for t in ticket_rows]
    ids: set[str] = {t["batch_id"] for t in ticket_rows}
    if ticket_ids:
        placeholders = ",".join("?" for _ in ticket_ids)
        for row in ctx.store.conn.execute(
                f"SELECT DISTINCT b.batch_id AS batch_id, b.received_at AS received_at "
                f"FROM batch_tickets bt JOIN batches b ON b.batch_id = bt.batch_id "
                f"WHERE bt.ticket_id IN ({placeholders})", ticket_ids):
            if row["received_at"] <= issuance_time:
                ids.add(row["batch_id"])
    return sorted(ids)


def scope_dedupe_keys(ctx: BuildContext) -> set[str]:
    """Dedupe keys of canonical tickets in this issuance scope."""
    return {t["dedupe_key"] for t in ctx.store.tickets_in_scope(ctx.issuance_id)}


# ---------------------------------------------------------------------------
# Sheet writers
# ---------------------------------------------------------------------------

def write_tickets(ctx: BuildContext) -> None:
    ws = ctx.sheets[SHEET_TICKETS]
    fmt = ctx.formats
    ws.set_column(0, 0, 20)
    ws.set_column(1, 1, 18)
    ws.set_column(2, 2, 6)
    ws.set_column(3, 3, 20)
    ws.set_column(4, 4, 16)
    ws.set_column(5, 5, 13)
    ws.set_column(6, 6, 12)
    ws.set_column(7, 7, 10)
    ws.set_column(8, 8, 16)
    ws.set_column(9, 9, 22)
    ws.set_column(10, 10, 24)
    ws.set_column(11, 11, 8)
    ws.set_column(12, 12, 13)
    ws.set_column(13, 13, 8)
    ws.set_column(14, 14, 8)
    ws.set_column(15, 15, 24)
    ws.set_column(16, 16, 20)

    ws.write(0, 0, f"原票台账 · {ctx.iss['label']}", fmt["title"])
    ws.write(1, 0,
             "本表是可回查的原始签发票（真实主键 ticket_id）。"
             "图与看板数值只汇总本版 scope_members 实际签发范围；"
             "更正产生新版本并以 correction_of 链回旧票。",
             fmt["note"])
    ws.merge_range(1, 0, 1, 16,
                   "本表是可回查的原始签发票（真实主键 ticket_id）。"
                   "图与看板数值只汇总本版 scope_members 实际签发范围；"
                   "更正产生新版本并以 correction_of 链回旧票。",
                   fmt["note"])

    headers = ["ticket_id 原票主键", "report_id 报量项", "版本",
               "correction_of 更正自", "台账状态", "station_id",
               "站点名称", "region_id", "source_id 来源", "来源名称",
               "batch_id 批次", "班次", "业务日期", "星期", "数量",
               "dedupe_key 去重键", "接收时间"]
    header_row = 2
    for col, text in enumerate(headers):
        ws.write(header_row, col, text, fmt["header"])

    def write_ticket_row(r: int, ticket, *, scope_row: bool) -> None:
        station = ctx.store.station(ticket["station_id"])
        batch_id = ctx.store.active_batch_id_for_ticket(ticket, ctx.iss)
        round_label = "上午" if ticket["round"] == "morning" else "收班"
        status_text = ("本版签发（实际范围）" if scope_row
                       else "历史版本 · 已被更正替代（主键保留可回查）")
        values = [
            (0, ticket["ticket_id"], fmt["value_mono"]),
            (1, ticket["report_id"], fmt["value_mono"]),
            (2, ticket["version"], fmt["num"]),
            (3, ticket["correction_of"] or "—", fmt["value_mono"]),
            (4, status_text, fmt["dup_ok"] if scope_row else fmt["dup_bad"]),
            (5, ticket["station_id"], fmt["value_mono"]),
            (6, station["name"], fmt["value"]),
            (7, station["region_id"], fmt["value_mono"]),
            (8, ticket["source_id"], fmt["value_mono"]),
            (9, ticket["source_name"], fmt["value"]),
            (10, batch_id, fmt["value_mono"]),
            (11, round_label, fmt["value"]),
            (12, ticket["business_date"], fmt["value_mono"]),
            (13, weekday_cn(ticket["business_date"]), fmt["value"]),
            (14, float(ticket["quantity"]), fmt["num_bold"]),
            (15, ticket["dedupe_key"], fmt["value_mono"]),
            (16, ticket["received_at"], fmt["value_mono"]),
        ]
        for col, value, cell_fmt in values:
            if isinstance(value, float):
                ws.write_number(r, col, value, cell_fmt)
            elif col == 2:
                ws.write_number(r, col, int(value), cell_fmt)
            else:
                ws.write_string(r, col, str(value), cell_fmt)
        ctx.ticket_anchors[ticket["ticket_id"]] = (
            f"{SHEET_TICKETS}!$A${r + 1}")

    r = header_row + 1
    for ticket in ctx.store.tickets_in_scope(ctx.issuance_id):
        write_ticket_row(r, ticket, scope_row=True)
        r += 1

    history = ctx.store.history_predecessors(ctx.issuance_id)
    if history:
        r += 1
        ws.merge_range(r, 0, r, 16,
                       "历史版本与更正链：以下旧票不在本版签发图范围内，"
                       "但按真实 ticket_id 永久保留、仍可定位。",
                       fmt["history_title"])
        r += 1
        for col, text in enumerate(headers):
            ws.write(r, col, text, fmt["header"])
        r += 1
        for ticket in history:
            write_ticket_row(r, ticket, scope_row=False)
            r += 1

    ws.freeze_panes(header_row + 1, 0)


def write_batches(ctx: BuildContext) -> None:
    ws = ctx.sheets[SHEET_BATCHES]
    fmt = ctx.formats
    widths = [24, 26, 24, 24, 12, 13, 13, 12, 18, 22, 20]
    for col, width in enumerate(widths):
        ws.set_column(col, col, width)

    ws.write(0, 0, f"来源批次与原始来件流水 · {ctx.iss['label']}", fmt["title"])
    included_ids = scope_batch_ids(ctx)
    included_set = set(included_ids)
    batch_rows = [ctx.store.conn.execute(
        "SELECT * FROM batches WHERE batch_id=?", (bid,)).fetchone()
        for bid in included_ids]
    batch_rows = [b for b in batch_rows if b is not None]
    batch_rows.sort(key=lambda b: (b["received_at"], b["batch_id"]))

    ws.write(2, 0, "一、批次登记（仅本版签发原票涉及的批次；换批不改 ticket 主键）",
             fmt["section"])
    ws.merge_range(2, 0, 2, 4,
                   "一、批次登记（仅本版签发原票涉及的批次；换批不改 ticket 主键）",
                   fmt["section"])
    batch_headers = ["batch_id", "批次说明", "接收时间", "替换批次", "备注"]
    for col, text in enumerate(batch_headers):
        ws.write(3, col, text, fmt["header"])
    r = 4
    for batch in batch_rows:
        replacement = "—"
        if batch["replaced_by"] and batch["replaced_by"] in included_set:
            replacement = batch["replaced_by"]
        note = ("存在替换导出；ticket 主键不变" if replacement != "—"
                else "本版签发有效批次")
        ws.write_string(r, 0, batch["batch_id"], fmt["value_mono"])
        ws.write_string(r, 1, batch["title"], fmt["value"])
        ws.write_string(r, 2, batch["received_at"], fmt["value_mono"])
        ws.write_string(r, 3, replacement, fmt["value_mono"])
        ws.write_string(r, 4, note, fmt["value"])
        r += 1

    r += 1
    section_row = r
    ws.merge_range(r, 0, r, 10,
                   "二、原始来件流水：两泵独立来件按票汇总；同份重投保留流水、"
                   "按 dedupe_key 判重后只计一张原票。",
                   fmt["section"])
    r += 1
    ingest_headers = ["ingest_id 流水主键", "batch_id", "来源票号",
                      "dedupe_key", "station_id", "原始日期", "原始数量",
                      "payload_sha", "接收时间", "重投判定", "入册 ticket_id"]
    for col, text in enumerate(ingest_headers):
        ws.write(r, col, text, fmt["header"])
    r += 1

    dedupe_to_ticket = {
        t["dedupe_key"]: t["ticket_id"]
        for t in ctx.store.conn.execute("SELECT ticket_id,dedupe_key FROM tickets")
    }
    scope_keys = scope_dedupe_keys(ctx)

    for ingest in ctx.store.ingest_rows_for_batches(included_ids):
        # Keep only raw submissions that belong to this issuance's canonical
        # scope (the duplicate re-upload shares the scope ticket's key).
        if ingest["dedupe_key"] not in scope_keys:
            continue
        tid = dedupe_to_ticket.get(ingest["dedupe_key"], "")
        if ingest["duplicate_of_ingest"]:
            verdict = (f"同份重投：与 {ingest['duplicate_of_ingest']} "
                       f"同一来源票号/dedupe_key，不重复计量，合并入 {tid}")
            verdict_fmt = fmt["dup_bad"]
        else:
            verdict = "独立来件：来源票号/dedupe_key 不同，与其他来源相加"
            verdict_fmt = fmt["dup_ok"]
        ws.write_string(r, 0, ingest["ingest_id"], fmt["value_mono"])
        ws.write_string(r, 1, ingest["batch_id"], fmt["value_mono"])
        ws.write_string(r, 2, ingest["source_ticket_no"], fmt["value_mono"])
        ws.write_string(r, 3, ingest["dedupe_key"], fmt["value_mono"])
        ws.write_string(r, 4, ingest["station_id"], fmt["value_mono"])
        ws.write_string(r, 5, ingest["business_date"], fmt["value_mono"])
        ws.write_number(r, 6, float(ingest["quantity"]), fmt["num"])
        ws.write_string(r, 7, ingest["payload_sha"], fmt["value_mono"])
        ws.write_string(r, 8, ingest["received_at"], fmt["value_mono"])
        ws.write_string(r, 9, verdict, verdict_fmt)
        if tid and tid in ctx.ticket_anchors:
            ws.write_url(r, 10, ctx.internal_url(ctx.ticket_anchors[tid]),
                        fmt["ticket_link"], string=tid)
            ctx.add_link(SHEET_BATCHES, r, 10, ctx.ticket_anchors[tid],
                         None, ingest["station_id"], ingest["business_date"],
                         None, "batch-to-ticket", tid)
        else:
            ws.write_string(r, 10, tid or "未入册", fmt["value_mono"])
        r += 1
    ws.freeze_panes(section_row + 2, 0)


def write_evidence(ctx: BuildContext, station_ids: list[str]) -> None:
    ws = ctx.sheets[SHEET_EVIDENCE]
    fmt = ctx.formats
    widths = [22, 18, 6, 20, 16, 13, 24, 8, 8, 24]
    for col, width in enumerate(widths):
        ws.set_column(col, col, width)
    ws.write(0, 0, f"证据回查 · {ctx.iss['label']}（点查落点）", fmt["title"])
    ws.write(1, 0,
             "每个色块对应值班看板/区域图上的一个点；标题内含稳定定位键 "
             "EV|版本|station_id|日期|范围，票号链接到原票台账真实主键行。",
             fmt["note"])

    aggs = ctx.store.aggregates(ctx.issuance_id)
    date_axis = ctx.profile.date_axis

    def write_block(r: int, key: str, station_id: str, business_date: Optional[str],
                    scope: str, tickets: list) -> int:
        station = ctx.store.station(station_id)
        qty = sum(float(t["quantity"]) for t in tickets)
        if business_date is None:
            date_text = "全部日期"
        else:
            date_text = full_date_label(
                business_date, ctx.profile.is_compare(business_date))
        scope_text = SCOPE_LABELS[scope]
        title = (f"【点查证据】{station['name']}（{station_id}） · {date_text} "
                 f"· {scope_text} · 合计 {format_quantity(qty)}"
                 f"（{len(tickets)} 张原票）｜定位键 {key}")
        ws.merge_range(r, 0, r, 9, title, fmt["ev_title"])
        ws.set_row(r, 30)
        anchor = f"{SHEET_EVIDENCE}!$A${r + 1}"
        ctx.anchors[key] = anchor

        info = [
            ("站点主键", station_id),
            ("业务日期", date_text),
            ("查询范围", scope_text),
            ("已保存合计", format_quantity(qty)),
            ("原票数", str(len(tickets))),
        ]
        ir = r + 1
        ws.set_row(ir, 26)
        for idx, (label, value) in enumerate(info):
            label_col = idx * 2
            value_col = label_col + 1
            ws.write(ir, label_col, label, fmt["ev_info_key"])
            ws.write(ir, value_col, value, fmt["ev_info_val"])
        hr = r + 2
        headers = ["ticket_id", "report_id", "版本", "更正自(correction_of)",
                   "source_id", "来源名称", "当前批次", "班次", "数量",
                   "dedupe_key"]
        for c, text in enumerate(headers):
            ws.write(hr, c, text, fmt["header"])
        tr = hr + 1
        for ticket in tickets:
            round_label = "上午" if ticket["round"] == "morning" else "收班"
            batch_id = ctx.store.active_batch_id_for_ticket(ticket, ctx.iss)
            ws.write_url(tr, 0,
                         ctx.internal_url(ctx.ticket_anchors[ticket["ticket_id"]]),
                         fmt["ticket_link"], string=ticket["ticket_id"])
            ctx.add_link(SHEET_EVIDENCE, tr, 0,
                         ctx.ticket_anchors[ticket["ticket_id"]], key,
                         station_id, ticket["business_date"], scope,
                         "evidence-to-ticket", ticket["ticket_id"])
            ws.write_string(tr, 1, ticket["report_id"], fmt["value_mono"])
            ws.write_number(tr, 2, int(ticket["version"]), fmt["num"])
            corr = ticket["correction_of"]
            if corr and corr in ctx.ticket_anchors:
                ws.write_url(tr, 3, ctx.internal_url(ctx.ticket_anchors[corr]),
                             fmt["ticket_link"], string=corr)
            else:
                ws.write_string(tr, 3, corr or "—", fmt["value_mono"])
            ws.write_string(tr, 4, ticket["source_id"], fmt["value_mono"])
            ws.write_string(tr, 5, ticket["source_name"], fmt["value"])
            ws.write_string(tr, 6, batch_id, fmt["value_mono"])
            ws.write_string(tr, 7, round_label, fmt["value"])
            ws.write_number(tr, 8, float(ticket["quantity"]), fmt["num_bold"])
            ws.write_string(tr, 9, ticket["dedupe_key"], fmt["value_mono"])
            tr += 1
        if len(tickets) > 1:
            note = (f"本点由 {len(tickets)} 张来源不同的独立原票按主键相加；"
                    "若存在同 dedupe_key 的重投流水，已在来源批次页合并，不重复计数。")
            ws.merge_range(tr, 0, tr, 9, note, fmt["ev_note"])
            tr += 1
        return tr + 1  # blank separator row

    r = 3
    for sid in station_ids:
        key = evidence_key(ctx.issuance_id, sid, None, SCOPE_STATION)
        tickets = ctx.store.evidence_tickets(
            ctx.issuance_id, sid, None, SCOPE_STATION)
        r = write_block(r, key, sid, None, SCOPE_STATION, tickets)

        for day in date_axis:
            for scope, grid_scope in (
                (SCOPE_ALL, SCOPE_ALL),
                (SCOPE_MORNING, SCOPE_MORNING),
                (SCOPE_END, SCOPE_END),
            ):
                if (scope in (SCOPE_MORNING, SCOPE_END)
                        and not ctx.profile.show_round_blocks):
                    continue
                agg = aggs.get((sid, day, scope))
                if agg is None or not agg.ticket_ids:
                    continue
                key = evidence_key(ctx.issuance_id, sid, day, scope)
                tickets = ctx.store.evidence_tickets(
                    ctx.issuance_id, sid, day, scope)
                r = write_block(r, key, sid, day, scope, tickets)

    ctx.geometry["evidence_last_row"] = r
    ws.freeze_panes(3, 0)


def write_stations(ctx: BuildContext, station_ids: list[str]) -> None:
    ws = ctx.sheets[SHEET_STATIONS]
    fmt = ctx.formats
    widths = [16, 16, 10, 12, 9, 9, 14, 16]
    for col, width in enumerate(widths):
        ws.set_column(col, col, width)
    ws.write(0, 0, f"站点名册（稳定主键） · {ctx.iss['label']}", fmt["title"])
    ws.write(1, 0,
             "显示名称允许重复（同名站）；所有点查、图序列与定义名均以 "
             "station_id 为准。", fmt["note"])
    headers = ["station_id 主键", "站点显示名称", "region_id", "区域名称",
               "地图行", "地图列", "本版覆盖", "点查证据"]
    for col, text in enumerate(headers):
        ws.write(2, col, text, fmt["header"])
    for i, sid in enumerate(station_ids):
        r = 3 + i
        station = ctx.store.station(sid)
        region = ctx.store.conn.execute(
            "SELECT * FROM regions WHERE region_id=?",
            (station["region_id"],)).fetchone()
        station_key = evidence_key(ctx.issuance_id, sid, None, SCOPE_STATION)
        anchor = ctx.anchors[station_key]
        ws.write_url(r, 0, ctx.internal_url(anchor), fmt["ticket_link"],
                     string=sid)
        ctx.add_link(SHEET_STATIONS, r, 0, anchor, station_key, sid, None,
                     SCOPE_STATION, "registry-key", sid)
        ws.write_string(r, 1, station["name"], fmt["grid_name"])
        ws.write_string(r, 2, station["region_id"], fmt["value_mono"])
        ws.write_string(r, 3, region["name"] if region else station["region_id"],
                        fmt["value"])
        ws.write_number(r, 4, int(station["map_row"]), fmt["num"])
        ws.write_number(r, 5, int(station["map_col"]), fmt["num"])
        ws.write_string(r, 6, ctx.issuance_id, fmt["value_mono"])
        ws.write_url(r, 7, ctx.internal_url(anchor), fmt["link_text"],
                     string="打开本站证据块")
        ctx.add_link(SHEET_STATIONS, r, 7, anchor, station_key, sid, None,
                     SCOPE_STATION, "registry-evidence", "打开本站证据块")
        ctx.wb.define_name(
            defined_name_token(sid),
            f"{SHEET_STATIONS}!$A${r + 1}")
    ws.freeze_panes(3, 0)


def _write_matrix(ctx: BuildContext, ws, start_row: int, title: str,
                 date_axis: list[str], columns: list[tuple[str, str]],
                 value_getter) -> tuple[int, dict]:
    """Write a date-rows × key-columns numeric matrix.

    ``columns`` is a list of ``(key, header_text)``.  ``value_getter(key,
    iso_date)`` returns ``None`` for an absent point or a number (including
    0) for a saved value.
    """
    fmt = ctx.formats
    ws.merge_range(start_row, 0, start_row, len(columns), title, fmt["section"])
    header_row = start_row + 1
    ws.write(header_row, 0, "业务日期（ISO + 星期）", fmt["header"])
    for col, (_key, header_text) in enumerate(columns, start=1):
        ws.write(header_row, col, header_text, fmt["header"])
    data_first = header_row + 1
    for i, day in enumerate(date_axis):
        r = data_first + i
        date_text = f"{day} {weekday_cn(day)}"
        if ctx.profile.is_compare(day):
            date_text += "（对照）"
        ws.write_string(r, 0, date_text, fmt["grid_date"])
        for col, (key, _header) in enumerate(columns, start=1):
            value = value_getter(key, day)
            if value is None:
                ws.write_blank(r, col, fmt["blank_cell"])
            else:
                ws.write_number(r, col, float(value), fmt["num"])
    data_last = data_first + len(date_axis) - 1
    geometry = {
        "title_row": start_row,
        "header_row": header_row,
        "data_first": data_first,
        "data_last": data_last,
        "date_col": 0,
        "columns": [
            {"key": key, "col": col,
             "header_cell": f"{SHEET_DATA}!{xl_rowcol_to_cell(header_row, col)}"}
            for col, (key, _h) in enumerate(columns, start=1)
        ],
    }
    return data_last + 2, geometry


def write_data(ctx: BuildContext, station_ids: list[str],
               region_ids: list[str]) -> None:
    ws = ctx.sheets[SHEET_DATA]
    fmt = ctx.formats
    ws.set_column(0, 0, 24)
    ws.set_column(1, 12, 20)

    ws.write(0, 0, f"看板数据 · {ctx.iss['label']}（图表唯一数值源 / 已保存值）",
             fmt["title"])
    ws.write(1, 0,
             "所有图均引用本页类型化数值矩阵；空白单元格=该实际签发范围无点"
             "（Excel 按 gap 显示），0 是真实保存的零报量。", fmt["note"])

    meta_rows = [
        ("版本号 issuance_id", ctx.issuance_id),
        ("版本名称", ctx.iss["label"]),
        ("签发时间", ctx.iss["issued_at"]),
        ("筛区-日期轴（列顺序，ISO）", ",".join(ctx.profile.date_axis)),
        ("筛区-日期轴（显示）",
         " | ".join(short_date_label(d, ctx.profile.is_compare(d))
                    for d in ctx.profile.date_axis)),
        ("筛区-班次", "上午 + 收班" if ctx.profile.show_round_blocks else "合计"),
        ("真实覆盖-站点主键（矩阵列顺序）", ",".join(station_ids)),
        ("真实覆盖-区域主键", ",".join(region_ids)),
        ("真实覆盖-签发原票数", str(len(ctx.store.tickets_in_scope(ctx.issuance_id)))),
        ("主键策略", "station_id / ticket_id / report_id+version / dedupe_key"),
        ("一致性", "站图引用站点合计矩阵；区域图引用区域合计矩阵；"
                  "版本、筛区、覆盖与封面/值班看板/区域图完全一致"),
    ]
    r = 3
    for key, value in meta_rows:
        ws.write(r, 0, key, fmt["key"])
        ws.merge_range(r, 1, r, 11, value, fmt["value"])
        r += 1

    aggs = ctx.store.aggregates(ctx.issuance_id)

    def station_value(sid: str, day: str, scope: str = SCOPE_ALL):
        agg = aggs.get((sid, day, scope))
        return None if agg is None else agg.quantity

    station_columns = [
        (sid, f"{ctx.store.station(sid)['name']}（{sid}）") for sid in station_ids
    ]
    next_row, station_geo = _write_matrix(
        ctx, ws, 16,
        "站点合计矩阵（站图数据源；按实际签发范围汇总，空=无点）",
        ctx.profile.date_axis, station_columns,
        lambda sid, day: station_value(sid, day, SCOPE_ALL))
    ctx.geometry["station_matrix"] = station_geo

    if ctx.profile.show_round_blocks:
        next_row, morning_geo = _write_matrix(
            ctx, ws, next_row,
            "上午矩阵（morning）", ctx.profile.date_axis, station_columns,
            lambda sid, day: station_value(sid, day, SCOPE_MORNING))
        ctx.geometry["morning_matrix"] = morning_geo
        next_row, end_geo = _write_matrix(
            ctx, ws, next_row,
            "收班矩阵（shift_end）", ctx.profile.date_axis, station_columns,
            lambda sid, day: station_value(sid, day, SCOPE_END))
        ctx.geometry["end_matrix"] = end_geo

    region_columns = []
    for rid in region_ids:
        region = ctx.store.conn.execute(
            "SELECT * FROM regions WHERE region_id=?", (rid,)).fetchone()
        region_columns.append((rid, f"{region['name'] if region else rid}（{rid}）"))

    def region_value(rid: str, day: str):
        total = 0.0
        found = False
        for sid in station_ids:
            if ctx.store.station(sid)["region_id"] != rid:
                continue
            agg = aggs.get((sid, day, SCOPE_ALL))
            if agg is not None:
                total += agg.quantity
                found = True
        return total if found else None

    next_row, region_geo = _write_matrix(
        ctx, ws, next_row,
        "区域合计矩阵（区域图数据源；与站图同一版本/筛区/覆盖）",
        ctx.profile.date_axis, region_columns, region_value)
    ctx.geometry["region_matrix"] = region_geo


def _write_value_grid(ctx: BuildContext, ws, start_row: int, title: str,
                      scope: str, station_ids: list[str]) -> int:
    """Write a clickable station × date grid; returns the next free row."""
    fmt = ctx.formats
    date_axis = ctx.profile.date_axis
    aggs = ctx.store.aggregates(ctx.issuance_id)

    ws.merge_range(start_row, 0, start_row, 2 + len(date_axis), title,
                  fmt["section"])
    header_display = start_row + 1
    header_iso = start_row + 2
    ws.write(header_display, 0, "站点", fmt["header"])
    ws.write(header_display, 1, "station_id（主键）", fmt["header"])
    ws.write(header_iso, 0, "", fmt["header"])
    ws.write(header_iso, 1, "", fmt["iso_header"])
    for j, day in enumerate(date_axis):
        col = 2 + j
        ws.write(header_display, col,
                 short_date_label(day, ctx.profile.is_compare(day)),
                 fmt["grid_date"])
        ws.write(header_iso, col, day, fmt["iso_header"])
        ws.set_column(col, col, 15)

    data_start = header_iso + 1
    for i, sid in enumerate(station_ids):
        r = data_start + i
        station = ctx.store.station(sid)
        ws.write_string(r, 0, station["name"], fmt["grid_name"])
        ws.write_string(r, 1, sid, fmt["grid_key"])
        for j, day in enumerate(date_axis):
            col = 2 + j
            agg = aggs.get((sid, day, scope))
            if agg is None or not agg.ticket_ids:
                ws.write_blank(r, col, fmt["blank_cell"])
                continue
            key = evidence_key(ctx.issuance_id, sid, day, scope)
            anchor = ctx.anchors[key]
            display = format_quantity(agg.quantity)
            tip = (f"点查回查：{sid} {full_date_label(day)} "
                   f"{SCOPE_LABELS[scope]} 合计 {display}，"
                   f"{agg.ticket_count} 张原票（定位键 {key}）")
            ws.write_url(r, col, ctx.internal_url(anchor), fmt["link_value"],
                          string=display, tip=tip)
            ctx.add_link(SHEET_DASH, r, col, anchor, key, sid, day, scope,
                         "dashboard-cell", display)
    return data_start + len(station_ids) + 1


def write_dashboard(ctx: BuildContext, station_ids: list[str]) -> None:
    ws = ctx.sheets[SHEET_DASH]
    fmt = ctx.formats
    ws.set_column(0, 0, 18)
    ws.set_column(1, 1, 16)
    for j in range(len(ctx.profile.date_axis)):
        ws.set_column(2 + j, 2 + j, 15)
    ws.set_column(2 + len(ctx.profile.date_axis), 12, 4)

    ws.write(0, 0, f"值班看板 · {ctx.iss['label']}", fmt["title"])
    ws.write(1, 0,
             f"版本 {ctx.issuance_id}｜筛区：全部签发区域与班次｜"
             f"日期轴：{', '.join(ctx.profile.date_axis)}｜"
             "点击数值点按主键回查原票（同名站也不会跳错）。",
             fmt["subtitle"])
    ws.merge_range(1, 0, 1, 8,
                   f"版本 {ctx.issuance_id}｜筛区：全部签发区域与班次｜"
                   f"日期轴：{', '.join(ctx.profile.date_axis)}｜"
                   "点击数值点按主键回查原票（同名站也不会跳错）。",
                   fmt["subtitle"])
    ws.write(2, 0,
             "读法：总览=上午+收班现行签发票之和；空白=该版实际范围无点"
             "（不是 0）；0 仍显示为可点的零报量。", fmt["note"])

    next_row = _write_value_grid(
        ctx, ws, start_row=4,
        title="一、值班量总览（上午 + 收班 · 按实际签发范围）",
        scope=SCOPE_ALL, station_ids=station_ids)
    if ctx.profile.show_round_blocks:
        next_row = _write_value_grid(
            ctx, ws, start_row=next_row,
            title="二、上午报量（morning 批次）",
            scope=SCOPE_MORNING, station_ids=station_ids)
        next_row = _write_value_grid(
            ctx, ws, start_row=next_row,
            title="三、收班报量（shift_end 更正/新来源）",
            scope=SCOPE_END, station_ids=station_ids)

    # ---- station chart (站图), sourced from the typed data matrix -------
    geo = ctx.geometry["station_matrix"]
    chart = ctx.wb.add_chart({"type": ctx.profile.chart_type})
    for idx, col_info in enumerate(geo["columns"]):
        col = col_info["col"]
        color = SERIES_COLORS[idx % len(SERIES_COLORS)]
        rng_values = (
            f"={SHEET_DATA}!{xl_rowcol_to_cell(geo['data_first'], col)}:"
            f"{xl_rowcol_to_cell(geo['data_last'], col)}")
        rng_cats = (
            f"={SHEET_DATA}!{xl_rowcol_to_cell(geo['data_first'], 0)}:"
            f"{xl_rowcol_to_cell(geo['data_last'], 0)}")
        chart.add_series({
            "name": f"={col_info['header_cell']}",
            "categories": rng_cats,
            "values": rng_values,
            "line": {"width": 2.5, "color": color},
            "marker": {"type": "circle", "size": 8,
                       "fill": {"color": color},
                       "border": {"color": "#1A1A1A"}},
            "data_labels": {"value": True, "num_format": "0",
                            "font": {"size": 9, "bold": True}},
        })
    chart.set_title({"name": f"站图 · {ctx.issuance_id} · "
                             f"{ctx.iss['label']}（实际签发范围）"})
    chart.set_x_axis({"name": "业务日期", "num_font": {"size": 10}})
    chart.set_y_axis({"name": "报量（已保存值）", "num_font": {"size": 10}})
    chart.set_legend({"position": "bottom"})
    chart.set_size({"width": 780, "height": 420})
    ws.insert_chart(4, 9, chart)
    ctx.geometry["station_chart"] = {
        "sheet": SHEET_DASH, "anchor_row": 4, "anchor_col": 9,
        "series_count": len(geo["columns"])}


def write_map(ctx: BuildContext, station_ids: list[str],
              region_ids: list[str]) -> None:
    ws = ctx.sheets[SHEET_MAP]
    fmt = ctx.formats
    ws.hide_gridlines(2)
    for col in range(0, 20):
        ws.set_column(col, col, 4.2)
    ws.set_column(21, 21, 4)
    ws.set_column(22, 24, 26)

    ws.merge_range(0, 0, 0, 19,
                   f"区域图 · {ctx.iss['label']}（与站图同版本 / 同筛区 / "
                   "同真实覆盖；点击地图站点按 station_id 回查）",
                   fmt["map_title"])
    ws.merge_range(1, 0, 1, 19,
                   f"版本 {ctx.issuance_id}｜日期轴 {', '.join(ctx.profile.date_axis)}"
                   f"｜区域 {', '.join(region_ids)}｜站点 {', '.join(station_ids)}",
                   fmt["map_line"])

    regions = {r["region_id"]: r for r in ctx.store.regions()}
    used_regions = [rid for rid in region_ids if rid in regions]

    # Draw schematic region panels.
    for rid in used_regions:
        region = regions[rid]
        panel_fmt = ctx.wb.add_format({
            "bg_color": region["color"], "border": 1,
            "border_color": region["title_color"]})
        for rr in range(region["panel_row1"], region["panel_row2"] + 1):
            for cc in range(region["panel_col1"], region["panel_col2"] + 1):
                ws.write_blank(rr, cc, panel_fmt)
        title_fmt = ctx.wb.add_format({
            "bold": True, "font_size": 12, "font_color": "#FFFFFF",
            "bg_color": region["title_color"], "border": 1,
            "align": "left", "valign": "vcenter"})
        ws.write_string(region["panel_row1"], region["panel_col1"],
                        region["name"], title_fmt)

    aggs = ctx.store.aggregates(ctx.issuance_id)
    primary_date = ctx.store.covered_dates(ctx.issuance_id)[-1]

    # Clickable station markers keyed by station_id.
    marker_registry = []
    for sid in station_ids:
        station = ctx.store.station(sid)
        region = regions[station["region_id"]]
        agg = aggs.get((sid, primary_date, SCOPE_ALL))
        qty_text = format_quantity(agg.quantity) if agg else "—"
        marker_text = (f"{station['name']}\n{sid}\n"
                       f"{primary_date[5:]} {qty_text}")
        marker_fmt = ctx.wb.add_format({
            "bold": True, "font_size": 10, "font_color": "#FFFFFF",
            "bg_color": region["title_color"], "border": 2,
            "align": "center", "valign": "vcenter", "text_wrap": True})
        key = evidence_key(ctx.issuance_id, sid, None, SCOPE_STATION)
        anchor = ctx.anchors[key]
        ws.set_row(station["map_row"], 46)
        ws.set_column(station["map_col"], station["map_col"], 13)
        ws.write_url(station["map_row"], station["map_col"],
                     ctx.internal_url(anchor), marker_fmt,
                     string=marker_text,
                     tip=f"区域图点查：{sid}（显示名 {station['name']}）→ {key}")
        ctx.add_link(SHEET_MAP, station["map_row"], station["map_col"], anchor,
                     key, sid, None, SCOPE_STATION, "map-marker", marker_text)
        marker_registry.append((
            xl_rowcol_to_cell(station["map_row"], station["map_col"]),
            sid, station["name"], key))

    # Legend and machine-readable marker index.
    ws.write(2, 22, "图例 / 点查定位索引", fmt["legend_key"])
    lr = 3
    for rid in used_regions:
        region = regions[rid]
        chip = ctx.wb.add_format({"bg_color": region["title_color"],
                                  "border": 1})
        ws.write_blank(lr, 22, chip)
        ws.write_string(lr, 23, f"{region['name']}（{rid}）", fmt["value"])
        lr += 1
    lr += 1
    reg_headers = ["marker 单元格", "station_id（真实主键）", "显示名", "证据定位键"]
    for c, text in enumerate(reg_headers):
        ws.write(lr, 22 + c, text, fmt["registry_header"])
    # Write registry across columns V..Y (22..25) with explicit placement.
    lr += 1
    for ref, sid, name, key in marker_registry:
        ws.write_string(lr, 22, ref, fmt["registry_cell"])
        ws.write_string(lr, 23, sid, fmt["registry_cell"])
        ws.write_string(lr, 24, name, fmt["registry_cell"])
        ws.write_string(lr, 25, key, fmt["registry_cell"])
        lr += 1
    ws.merge_range(lr + 1, 22, lr + 2, 25,
                   "同名站（显示名相同）依靠 station_id 与定位键区分；"
                   "插入对照日期或调整布局不改变上述映射。", fmt["note"])

    # ---- region chart (区域图), same scope as the station chart ---------
    geo = ctx.geometry["region_matrix"]
    chart = ctx.wb.add_chart({"type": "column"})
    palette = ["#1F3864", "#375623", "#833C00", "#7F6000"]
    for idx, col_info in enumerate(geo["columns"]):
        col = col_info["col"]
        chart.add_series({
            "name": f"={col_info['header_cell']}",
            "categories": (f"={SHEET_DATA}!{xl_rowcol_to_cell(geo['data_first'], 0)}:"
                          f"{xl_rowcol_to_cell(geo['data_last'], 0)}"),
            "values": (f"={SHEET_DATA}!{xl_rowcol_to_cell(geo['data_first'], col)}:"
                       f"{xl_rowcol_to_cell(geo['data_last'], col)}"),
            "fill": {"color": palette[idx % len(palette)]},
            "data_labels": {"value": True, "num_format": "0",
                            "font": {"size": 9, "bold": True}},
        })
    chart.set_title({"name": f"区域图 · {ctx.issuance_id} · "
                             f"{ctx.iss['label']}（区域按日合计，同站图范围）"})
    chart.set_x_axis({"name": "业务日期", "num_font": {"size": 10}})
    chart.set_y_axis({"name": "区域报量合计", "num_font": {"size": 10}})
    chart.set_legend({"position": "bottom"})
    chart.set_size({"width": 780, "height": 380})
    chart.set_style(10)
    ws.insert_chart(16, 0, chart)
    ctx.geometry["region_chart"] = {
        "sheet": SHEET_MAP, "anchor_row": 16, "anchor_col": 0,
        "series_count": len(geo["columns"])}


def write_cover(ctx: BuildContext, station_ids: list[str],
                region_ids: list[str]) -> None:
    ws = ctx.sheets[SHEET_COVER]
    fmt = ctx.formats
    ws.set_column(0, 0, 30)
    ws.set_column(1, 7, 34)
    ws.write(0, 0, f"值班看板工作簿 · {ctx.iss['label']}", fmt["title"])
    ws.write(1, 0,
             "一册查询上午与收班量；图、已保存值、来源票三者按同一实际签发范围对齐。",
             fmt["subtitle"])

    scope_tickets = ctx.store.tickets_in_scope(ctx.issuance_id)
    batch_ids = scope_batch_ids(ctx)
    batches = [ctx.store.conn.execute(
        "SELECT * FROM batches WHERE batch_id=?", (bid,)).fetchone()
        for bid in batch_ids]
    batches = [b for b in batches if b is not None]
    region_names = {r["region_id"]: r["name"] for r in ctx.store.regions()}
    region_filter_text = "、".join(
        f"{region_names.get(rid, rid)}({rid})" for rid in region_ids)
    rows = [
        ("版本号（真实版本主键）", ctx.issuance_id),
        ("版本名称", ctx.iss["label"]),
        ("签发时间", ctx.iss["issued_at"]),
        ("签发范围说明", ctx.iss["note"]),
        ("筛区 · 区域", region_filter_text),
        ("筛区 · 班次", "上午 morning + 收班 shift_end"),
        ("筛区 · 日期轴", "、".join(
            full_date_label(d, ctx.profile.is_compare(d))
            for d in ctx.profile.date_axis)),
        ("真实覆盖 · 站点数", str(len(station_ids))),
        ("真实覆盖 · station_id", "、".join(station_ids)),
        ("真实覆盖 · 区域数", str(len(region_ids))),
        ("真实覆盖 · 签发原票数", str(len(scope_tickets))),
        ("真实覆盖 · 来源批次", "、".join(b["batch_id"] for b in batches)),
        ("重投与独立来源规则",
         "同 dedupe_key=同份重投，只计一张原票；不同 source_id/dedupe_key="
         "两泵独立来件，数量相加。"),
        ("更正规则",
         "更正以 report_id 串联新版本 ticket，可改日期与数量；旧版工作簿"
         "冻结原签发范围，旧票按 ticket_id 永久可定位。"),
        ("站图/区域图一致性",
         "两图共用 看板数据 矩阵、同一版本号、同一筛区日期/班次/区域与"
         "同一 station_id 覆盖集合。"),
        ("点查主键策略",
         "所有点查链接目标携带 EV|版本|station_id|日期|范围 定位键；"
         "站点名册定义名 STN_<station_id>；不按显示名或列位置跳转。"),
    ]
    r = 3
    for key, value in rows:
        ws.write(r, 0, key, fmt["key"])
        ws.merge_range(r, 1, r, 7, value, fmt["value"])
        ws.set_row(r, 30 if len(str(value)) > 60 else 20)
        r += 1

    r += 1
    ws.write(r, 0, "工作表导航（内部链接）", fmt["section"])
    ws.merge_range(r, 0, r, 7, "工作表导航（内部链接）", fmt["section"])
    r += 1
    for name in SHEET_ORDER:
        if name == SHEET_COVER:
            continue
        ws.write_url(r, 0, f"internal:{name}!$A$1", fmt["nav_link"], string=name)
        r += 1

    ctx.wb.set_properties({
        "title": f"值班看板 {ctx.issuance_id} {ctx.iss['label']}",
        "author": "GSB1109-PERSONAL-62978 duty dashboard",
        "subject": "morning/shift-end duty board with keyed evidence",
        "comments": "Charts, saved aggregates and source tickets share one "
                    "issued scope and primary-key navigation.",
    })


def build_workbook(store: DashboardStore, issuance_id: str, out_path: str | Path,
                   profile: LayoutProfile) -> BuildResult:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb = xlsxwriter.Workbook(str(out_path))
    ctx = BuildContext(wb, store, issuance_id, profile, str(out_path))

    station_ids = display_station_ids(ctx)
    region_ids = region_order_for(ctx, station_ids)
    ctx.geometry["station_ids"] = station_ids
    ctx.geometry["region_ids"] = region_ids
    ctx.geometry["date_axis"] = list(profile.date_axis)

    # Content in dependency order (tab order was fixed at sheet creation).
    write_tickets(ctx)
    write_batches(ctx)
    write_evidence(ctx, station_ids)
    write_stations(ctx, station_ids)
    write_data(ctx, station_ids, region_ids)
    write_dashboard(ctx, station_ids)
    write_map(ctx, station_ids, region_ids)
    write_cover(ctx, station_ids, region_ids)

    wb.close()

    result = BuildResult(
        path=str(out_path),
        issuance_id=issuance_id,
        layout_id=profile.layout_id,
        links=ctx.links,
        anchors=ctx.anchors,
        ticket_anchors=ctx.ticket_anchors,
        geometry=ctx.geometry,
        meta={
            "label": ctx.iss["label"],
            "issued_at": ctx.iss["issued_at"],
            "note": ctx.iss["note"],
            "station_ids": station_ids,
            "region_ids": region_ids,
            "date_axis": list(profile.date_axis),
            "compare_dates": sorted(profile.compare_dates),
            "scope_ticket_ids": [
                t["ticket_id"] for t in store.tickets_in_scope(issuance_id)],
        },
    )
    return result
