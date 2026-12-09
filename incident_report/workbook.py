"""Render reviewable shift and daily workbooks with XlsxWriter."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import xlsxwriter

from .model import (
    PhysicalEvent,
    Report,
    SyncWindow,
    ZoneCoveragePiece,
    ZoneSyncLine,
    build_sync_evidence,
    build_zone_sync,
    primary_submissions,
)

NAVY = "#1F3864"
BLUE = "#2F5597"
PALE_GREEN = "#E2EFDA"
PALE_AMBER = "#FFF2CC"
PALE_GREY = "#F2F2F2"

DATE_FORMAT = "yyyy-mm-dd"
DATETIME_FORMAT = "yyyy-mm-dd hh:mm"
DATETIME_SECONDS_FORMAT = "yyyy-mm-dd hh:mm:ss"
HOURS_FORMAT = "0.00"
RATE_FORMAT = "0.0000"

ZONE_LABELS = {"Asia/Shanghai": "上海", "Asia/Kolkata": "加尔各答"}


@dataclass
class Styles:
    title: object
    subtitle: object
    section: object
    header: object
    text: object
    wrap: object
    date: object
    datetime: object
    datetime_seconds: object
    hours: object
    rate: object
    integer: object
    good: object
    warn: object
    link: object
    note: object
    key: object


def _styles(book) -> Styles:
    base = {"font_name": "Calibri", "font_size": 10}
    edge = {"border": 1, "border_color": "#D9D9D9"}
    center = {"align": "center"}
    return Styles(
        title=book.add_format(
            {**base, "bold": True, "font_size": 18, "font_color": NAVY}
        ),
        subtitle=book.add_format({**base, "italic": True, "font_color": "#666666"}),
        section=book.add_format(
            {
                **base,
                "bold": True,
                "font_size": 11,
                "font_color": "#FFFFFF",
                "bg_color": BLUE,
                "valign": "vcenter",
            }
        ),
        header=book.add_format(
            {
                **base,
                "bold": True,
                "font_color": "#FFFFFF",
                "bg_color": NAVY,
                **edge,
                "text_wrap": True,
                "valign": "vcenter",
                **center,
            }
        ),
        text=book.add_format({**base, **edge, "valign": "vcenter"}),
        wrap=book.add_format({**base, **edge, "text_wrap": True, "valign": "top"}),
        date=book.add_format({**base, "num_format": DATE_FORMAT, **edge, **center}),
        datetime=book.add_format(
            {**base, "num_format": DATETIME_FORMAT, **edge, **center}
        ),
        datetime_seconds=book.add_format(
            {**base, "num_format": DATETIME_SECONDS_FORMAT, **edge, **center}
        ),
        hours=book.add_format({**base, "num_format": HOURS_FORMAT, **edge, **center}),
        rate=book.add_format({**base, "num_format": RATE_FORMAT, **edge, **center}),
        integer=book.add_format({**base, "num_format": "0", **edge, **center}),
        good=book.add_format(
            {**base, "bg_color": PALE_GREEN, "border": 1, "border_color": "#A9D08E", **center}
        ),
        warn=book.add_format(
            {**base, "bg_color": PALE_AMBER, "border": 1, "border_color": "#FFD966", **center}
        ),
        link=book.add_format(
            {**base, "font_color": "#0563C1", "underline": 1, **edge, **center}
        ),
        note=book.add_format(
            {**base, "text_wrap": True, "valign": "top", "font_color": "#595959"}
        ),
        key=book.add_format({**base, "bold": True, "font_color": NAVY}),
    )


def _local(at: datetime, zone: str) -> datetime:
    return at.astimezone(ZoneInfo(zone)).replace(tzinfo=None)


def _utc(at: datetime) -> datetime:
    return at.astimezone(timezone.utc).replace(tzinfo=None)


def _local_text(at: datetime, zone: str) -> str:
    return at.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M:%S %z")


def _utc_text(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _num(value: Optional[float], digits: int = 12) -> Optional[float]:
    return None if value is None else round(value, digits)


def _cached_rate(hours: float, count: int) -> object:
    return "#N/A" if hours <= 0 else _num(count / hours)


def _chart_rate(hours: float, count: int) -> Optional[float]:
    return None if hours <= 0 else _num(count / hours)


def _write(ws, row: int, col: int, value, fmt) -> None:
    if value is None:
        ws.write_blank(row, col, None, fmt)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        ws.write_number(row, col, value, fmt)
    else:
        ws.write_string(row, col, str(value), fmt)


def _formula(ws, row: int, col: int, formula: str, value, fmt) -> None:
    ws.write_formula(row, col, formula, fmt, "#N/A" if value is None else value)


def _title(ws, style: Styles, heading: str, subtitle: str) -> int:
    ws.hide_gridlines(2)
    ws.set_zoom(90)
    ws.write(0, 0, heading, style.title)
    ws.write(1, 0, subtitle, style.subtitle)
    ws.set_row(0, 28)
    ws.set_row(1, 20)
    return 3


def _section(ws, style: Styles, row: int, last_col: int, text: str) -> None:
    ws.merge_range(row, 0, row, last_col, text, style.section)
    ws.set_row(row, 22)


def _header(ws, style: Styles, row: int, labels: Sequence[str]) -> None:
    for col, label in enumerate(labels):
        ws.write(row, col, label, style.header)
    ws.set_row(row, 32)


def _widths(ws, widths: Sequence[float]) -> None:
    for col, width in enumerate(widths):
        ws.set_column(col, col, width)


def _link(ws, row: int, col: int, target: str, label: str, style: Styles) -> None:
    ws.write_url(row, col, f"internal:{target}", style.link, label)


def _finish(ws) -> None:
    ws.set_landscape()
    ws.fit_to_pages(1, 0)
    ws.set_margins(0.3, 0.3, 0.4, 0.4)


def _correction_day(report: Report, day: date, zone: str) -> str:
    notes = [
        f"{line.event.event_id} {line.correction_note}"
        for line in report.copy_corrected_events
        if line.business_date == day and line.shift.zone == zone
    ]
    return "；".join(notes)


def _correction_shift(report: Report, shift_id: str) -> str:
    notes = [
        f"{line.event.event_id} {line.correction_note}"
        for line in report.copy_corrected_events
        if line.shift.shift_id == shift_id
    ]
    return "；".join(notes)


def _sync_window(report: Report) -> Optional[SyncWindow]:
    for line in report.shift_lines:
        if line.coverage.complete and line.coverage.segments:
            return SyncWindow(
                window_id=f"SYNC-{line.shift.shift_id}",
                start=line.shift.start.astimezone(timezone.utc),
                end=line.shift.end.astimezone(timezone.utc),
                records=tuple(line.coverage.records),
                events=tuple(report.events),
            )
    return None


def _unique_events(
    zone_rows: Sequence[ZoneSyncLine], events: Sequence[PhysicalEvent]
) -> Tuple[PhysicalEvent, ...]:
    ids = sorted({event_id for row in zone_rows for event_id in row.event_ids})
    return tuple(event for event in events if event.event_id in ids)


def _actual_segments(window: SyncWindow) -> List[Tuple[str, datetime, datetime, str]]:
    coverage = window.coverage
    result = [("有效", seg.start, seg.end, seg.start_record) for seg in coverage.segments]
    result += [("停采", seg.start, seg.end, seg.start_record) for seg in coverage.stopped]
    return result


def write_report_workbook(
    report: Report, filename: str, zones: Sequence[str] = ("Asia/Shanghai", "Asia/Kolkata")
) -> Dict[str, object]:
    """Write a complete audit workbook and return verification metadata."""
    zones = tuple(zones)
    book = xlsxwriter.Workbook(
        filename,
        {
            "remove_timezone": True,
            "nan_inf_to_errors": True,
            "default_date_format": DATE_FORMAT,
            "strings_to_formulas": False,
        },
    )
    book.set_properties(
        {
            "title": "险情班表与日报",
            "subject": report.version,
            "author": "险情统计复核",
            "company": "生产运行",
            "comments": "有效观测以设备签到/停采/恢复记录为准；事件按物理事件编号去重。",
        }
    )
    style = _styles(book)

    sheet_names = [
        "导读",
        "日报",
        "班表",
        "班次明细",
        "覆盖明细",
        "事件台账",
        "原件",
        "设备记录",
        "更正",
        "同步报表",
        "同步证据",
        "同步事件",
        "同步合并事件",
        "复算",
    ]
    ws = {name: book.add_worksheet(name) for name in sheet_names}
    zone = report.shifts[0].zone

    # -------------------------------------------------------------- device records
    record_map: Dict[str, object] = {}
    for coverage in report.coverages.values():
        for record in coverage.records:
            record_map[record.record_id] = record
    records = sorted(record_map.values(), key=lambda item: (item.at, item.record_id))
    rec_rows: Dict[str, int] = {}
    _title(
        ws["设备记录"],
        style,
        "设备记录 · 签到、停采、恢复的完整证据",
        "覆盖明细只从这些记录推导；缺起止记录时对应班次标为待核",
    )
    _header(
        ws["设备记录"],
        style,
        3,
        ["记录编号", "当地时刻", "UTC 时刻", "状态", "动作", "适用班次", "原证据", "备注"],
    )
    _widths(ws["设备记录"], [16, 21, 22, 10, 10, 18, 52, 34])
    shift_for_record: Dict[str, str] = {}
    for shift in report.shifts:
        for record in report.coverages[shift.shift_id].records:
            shift_for_record[record.record_id] = shift.shift_id
    row = 4
    for record in records:
        rec_rows[record.record_id] = row
        _write(ws["设备记录"], row, 0, record.record_id, style.text)
        _write(ws["设备记录"], row, 1, _local_text(record.at, zone), style.text)
        _write(ws["设备记录"], row, 2, _utc_text(record.at), style.text)
        running = record.state.value == "running"
        _write(
            ws["设备记录"],
            row,
            3,
            "有效观测" if running else "停采",
            style.good if running else style.warn,
        )
        _write(ws["设备记录"], row, 4, record.action, style.text)
        _write(ws["设备记录"], row, 5, shift_for_record.get(record.record_id, "—"), style.text)
        _write(ws["设备记录"], row, 6, record.raw_reference, style.wrap)
        _write(ws["设备记录"], row, 7, record.remark, style.wrap)
        ws["设备记录"].set_row(row, 30)
        row += 1
    ws["设备记录"].freeze_panes(4, 0)
    ws["设备记录"].autofilter(3, 0, max(3, row - 1), 7)

    # -------------------------------------------------------------- coverage
    pieces = report.coverage_pieces
    piece_rows: Dict[Tuple[str, date, str], int] = {}
    _title(
        ws["覆盖明细"],
        style,
        "覆盖明细 · 有效与停采区间",
        "小时 =（UTC 结束 − UTC 开始）×24；待核片段的原始时长保留，但不进入有效工时合计",
    )
    _header(
        ws["覆盖明细"],
        style,
        3,
        [
            "班次",
            "业务日",
            "时区",
            "区间类型",
            "当地开始",
            "当地结束",
            "开始(UTC)",
            "结束(UTC)",
            "小时",
            "起始记录",
            "结束记录",
            "原证据",
        ],
    )
    _widths(ws["覆盖明细"], [16, 12, 19, 9, 17, 17, 18, 18, 8, 14, 14, 54])
    row = 4
    for piece in pieces:
        piece_rows[(piece.shift_id, piece.business_date, piece.kind)] = row
        _write(ws["覆盖明细"], row, 0, piece.shift_id, style.text)
        _write(ws["覆盖明细"], row, 1, piece.business_date.isoformat(), style.date)
        _write(ws["覆盖明细"], row, 2, piece.zone, style.text)
        label = piece.kind
        fmt = style.good if label == "有效" else style.warn
        _write(ws["覆盖明细"], row, 3, label, fmt)
        _write(
            ws["覆盖明细"],
            row,
            4,
            _local(piece.start, piece.zone).strftime("%Y-%m-%d %H:%M"),
            style.text,
        )
        _write(
            ws["覆盖明细"],
            row,
            5,
            _local(piece.end, piece.zone).strftime("%Y-%m-%d %H:%M"),
            style.text,
        )
        ws["覆盖明细"].write_datetime(row, 6, _utc(piece.start), style.datetime_seconds)
        ws["覆盖明细"].write_datetime(row, 7, _utc(piece.end), style.datetime_seconds)
        _formula(
            ws["覆盖明细"],
            row,
            8,
            f"=(H{row + 1}-G{row + 1})*24",
            _num(piece.hours),
            style.hours,
        )
        _write(ws["覆盖明细"], row, 9, piece.start_record, style.text)
        _write(ws["覆盖明细"], row, 10, piece.end_record or "班次结束", style.text)
        references = []
        for record_id in (piece.start_record, piece.end_record):
            record = record_map.get(record_id) if record_id else None
            if record is not None:
                references.append(f"{record_id}：{record.raw_reference}")
        _write(ws["覆盖明细"], row, 11, "；".join(references) or "见设备记录", style.wrap)
        ws["覆盖明细"].set_row(row, 28)
        row += 1
    ws["覆盖明细"].freeze_panes(4, 0)
    ws["覆盖明细"].autofilter(3, 0, max(3, row - 1), 11)

    # -------------------------------------------------------------- originals
    primaries = primary_submissions(report.submissions)
    corrections_by_source = {
        correction.source_id: correction for correction in report.applied_corrections
    }
    _title(
        ws["原件"],
        style,
        "原件 · 每份来源件逐条留痕",
        "声称时间可以抄错；入班与计数一律回到事件台账的物理事件真正时间",
    )
    _header(
        ws["原件"],
        style,
        3,
        [
            "来源编号",
            "物理事件",
            "类型",
            "报送（当地）",
            "声称发生（当地）",
            "声称发生（UTC）",
            "物理发生（当地）",
            "是否主原件",
            "更正状态",
            "原证据",
            "备注",
            "事件下钻",
        ],
    )
    _widths(ws["原件"], [16, 14, 9, 20, 20, 21, 20, 10, 26, 46, 34, 9])
    sub_rows: Dict[str, int] = {}
    row = 4
    for submission in sorted(
        report.submissions, key=lambda item: (item.submitted_at, item.source_id)
    ):
        sub_rows[submission.source_id] = row
        line = next(
            (item for item in report.event_lines if item.event.event_id == submission.event_id),
            None,
        )
        event = next(
            (item for item in report.events if item.event_id == submission.event_id), None
        )
        shift = line.shift if line else report.shifts[0]
        _write(ws["原件"], row, 0, submission.source_id, style.text)
        _write(ws["原件"], row, 1, submission.event_id, style.text)
        _write(
            ws["原件"],
            row,
            2,
            submission.kind,
            style.good if submission.kind == "original" else style.text,
        )
        _write(ws["原件"], row, 3, _local_text(submission.submitted_at, shift.zone), style.text)
        _write(ws["原件"], row, 4, _local_text(submission.claimed_at, shift.zone), style.text)
        _write(ws["原件"], row, 5, _utc_text(submission.claimed_at), style.text)
        _write(
            ws["原件"],
            row,
            6,
            _local_text(event.occurred_at, shift.zone) if event else "—",
            style.text,
        )
        _write(
            ws["原件"],
            row,
            7,
            "是" if primaries.get(submission.event_id) is submission else "否",
            style.text,
        )
        correction = corrections_by_source.get(submission.source_id)
        _write(
            ws["原件"],
            row,
            8,
            f"{correction.correction_id} {correction.decision}" if correction else "—",
            style.warn if correction else style.text,
        )
        _write(ws["原件"], row, 9, submission.raw_reference, style.wrap)
        _write(ws["原件"], row, 10, submission.remark, style.wrap)
        ws["原件"].set_row(row, 30)
        row += 1
    ws["原件"].freeze_panes(4, 0)
    ws["原件"].autofilter(3, 0, max(3, row - 1), 11)

    # -------------------------------------------------------------- event ledger
    _title(
        ws["事件台账"],
        style,
        "事件台账 · 物理事件编号优先",
        "发生时间为真正时间；重复原件只作来源副本，不新增事件；停采/无观测列待核",
    )
    _header(
        ws["事件台账"],
        style,
        3,
        [
            "物理事件编号",
            "发生（当地）",
            "发生（UTC）",
            "业务日",
            "班次",
            "摘要",
            "等级",
            "状态",
            "判定依据",
            "主原件",
            "原件份数",
            "重复件已确认",
            "更正说明",
            "原证据",
            "确认计数",
            "原件下钻",
        ],
    )
    _widths(ws["事件台账"], [16, 20, 21, 12, 16, 26, 8, 9, 24, 15, 9, 10, 38, 46, 9, 9])
    event_rows: Dict[str, int] = {}
    row = 4
    for line in report.event_lines:
        event_rows[line.event.event_id] = row
        _write(ws["事件台账"], row, 0, line.event.event_id, style.text)
        _write(
            ws["事件台账"],
            row,
            1,
            _local_text(line.event.occurred_at, line.shift.zone),
            style.text,
        )
        _write(ws["事件台账"], row, 2, _utc_text(line.event.occurred_at), style.text)
        _write(ws["事件台账"], row, 3, line.business_date.isoformat(), style.date)
        _write(ws["事件台账"], row, 4, line.shift.shift_id, style.text)
        _write(ws["事件台账"], row, 5, line.event.summary, style.wrap)
        _write(ws["事件台账"], row, 6, line.event.severity, style.text)
        _write(
            ws["事件台账"],
            row,
            7,
            "确认" if line.confirmed else "待核",
            style.good if line.confirmed else style.warn,
        )
        _write(ws["事件台账"], row, 8, line.reason, style.wrap)
        _write(ws["事件台账"], row, 9, line.primary_source_id or "无原件", style.text)
        _write(ws["事件台账"], row, 10, line.source_count, style.integer)
        _write(ws["事件台账"], row, 11, "是" if line.duplicate_confirmed else "否", style.text)
        _write(ws["事件台账"], row, 12, line.correction_note or "—", style.wrap)
        _write(ws["事件台账"], row, 13, line.event.canonical_reference, style.wrap)
        _write(ws["事件台账"], row, 14, 1 if line.confirmed else 0, style.integer)
        if line.primary_source_id in sub_rows:
            _link(
                ws["事件台账"],
                row,
                15,
                f"原件!A{sub_rows[line.primary_source_id] + 1}",
                "原件",
                style,
            )
        else:
            _write(ws["事件台账"], row, 15, "—", style.text)
        ws["事件台账"].set_row(row, 32)
        row += 1
    ws["事件台账"].freeze_panes(4, 0)
    ws["事件台账"].autofilter(3, 0, max(3, row - 1), 15)
    for source_id, sub_row in sub_rows.items():
        submission = next(
            item for item in report.submissions if item.source_id == source_id
        )
        if submission.event_id in event_rows:
            _link(
                ws["原件"],
                sub_row,
                11,
                f"事件台账!A{event_rows[submission.event_id] + 1}",
                "事件",
                style,
            )
        else:
            _write(ws["原件"], sub_row, 11, "—", style.text)

    # -------------------------------------------------------------- shift detail
    _title(
        ws["班次明细"],
        style,
        "班次明细 · 班次 × 当地业务日",
        "同一班次的日期下钻；每行都可回到覆盖明细与事件台账原件",
    )
    _header(
        ws["班次明细"],
        style,
        3,
        [
            "班次",
            "业务日",
            "时区",
            "当日有效工时",
            "当日停采工时",
            "当日确认险情",
            "覆盖时段",
            "覆盖证据",
            "事件证据",
            "备注",
            "覆盖明细下钻",
        ],
    )
    _widths(ws["班次明细"], [16, 12, 19, 11, 11, 11, 42, 30, 22, 34, 9])
    detail_rows: Dict[Tuple[str, date], int] = {}
    row = 4
    for line in report.shift_lines:
        for slice_line in line.slices:
            detail_rows[(line.shift.shift_id, slice_line.business_date)] = row
            _write(ws["班次明细"], row, 0, line.shift.shift_id, style.text)
            _write(ws["班次明细"], row, 1, slice_line.business_date.isoformat(), style.date)
            _write(ws["班次明细"], row, 2, slice_line.zone, style.text)
            _formula(
                ws["班次明细"],
                row,
                3,
                f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$A$2:$A$200,A{row + 1},"
                f"覆盖明细!$B$2:$B$200,B{row + 1},覆盖明细!$D$2:$D$200,\"有效\")",
                _num(slice_line.hours),
                style.hours,
            )
            _formula(
                ws["班次明细"],
                row,
                4,
                f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$A$2:$A$200,A{row + 1},"
                f"覆盖明细!$B$2:$B$200,B{row + 1},覆盖明细!$D$2:$D$200,\"停采\")",
                _num(slice_line.stop_hours),
                style.hours,
            )
            _formula(
                ws["班次明细"],
                row,
                5,
                f"=COUNTIFS(事件台账!$E$2:$E$200,A{row + 1},事件台账!$D$2:$D$200,"
                f"B{row + 1},事件台账!$O$2:$O$200,1)",
                slice_line.incident_count,
                style.integer,
            )
            _write(ws["班次明细"], row, 6, slice_line.segment_text, style.wrap)
            _write(
                ws["班次明细"],
                row,
                7,
                "、".join(slice_line.coverage_evidence) or "无",
                style.wrap,
            )
            _write(
                ws["班次明细"],
                row,
                8,
                "、".join(slice_line.event_evidence) or "无",
                style.wrap,
            )
            correction = _correction_day(report, slice_line.business_date, slice_line.zone)
            _write(
                ws["班次明细"],
                row,
                9,
                "含更正：" + correction
                if correction
                else ("无有效观测" if slice_line.hours <= 0 else "按有效区间求和"),
                style.wrap,
            )
            cover_row = piece_rows.get(
                (line.shift.shift_id, slice_line.business_date, "有效"),
                piece_rows.get((line.shift.shift_id, slice_line.business_date, "停采"), 3),
            )
            _link(
                ws["班次明细"],
                row,
                10,
                f"覆盖明细!A{cover_row + 1}",
                "明细",
                style,
            )
            ws["班次明细"].set_row(row, 30)
            row += 1
    ws["班次明细"].freeze_panes(4, 0)
    ws["班次明细"].autofilter(3, 0, max(3, row - 1), 10)

    # -------------------------------------------------------------- shift summary
    _title(
        ws["班表"],
        style,
        "班表 · 每个物理班次只占一行",
        "跨零点仍是同一班次；按当地业务日拆行见班次明细",
    )
    _header(
        ws["班表"],
        style,
        3,
        [
            "班次",
            "时区",
            "当地开始",
            "当地结束",
            "跨当地午夜",
            "有效工时",
            "停采工时",
            "确认险情",
            "事件率(件/小时)",
            "覆盖状态",
            "业务日拆分",
            "更正/说明",
            "下钻",
        ],
    )
    _widths(ws["班表"], [16, 19, 17, 17, 9, 10, 10, 10, 14, 10, 24, 42, 9])
    shift_rows: Dict[str, int] = {}
    row = 4
    for line in report.shift_lines:
        shift_rows[line.shift.shift_id] = row
        _write(ws["班表"], row, 0, line.shift.shift_id, style.text)
        _write(ws["班表"], row, 1, line.shift.zone, style.text)
        ws["班表"].write_datetime(row, 2, _local(line.shift.start, line.shift.zone), style.datetime)
        ws["班表"].write_datetime(row, 3, _local(line.shift.end, line.shift.zone), style.datetime)
        _formula(
            ws["班表"],
            row,
            4,
            f"=IF(INT(D{row + 1})<>INT(C{row + 1}),\"是\",\"否\")",
            "是" if line.shift.crosses_local_midnight else "否",
            style.text,
        )
        _formula(
            ws["班表"],
            row,
            5,
            f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$A$2:$A$200,A{row + 1},"
            f"覆盖明细!$D$2:$D$200,\"有效\")",
            _num(line.hours),
            style.hours,
        )
        _formula(
            ws["班表"],
            row,
            6,
            f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$A$2:$A$200,A{row + 1},"
            f"覆盖明细!$D$2:$D$200,\"停采\")",
            _num(line.stop_hours),
            style.hours,
        )
        _formula(
            ws["班表"],
            row,
            7,
            f"=COUNTIFS(事件台账!$E$2:$E$200,A{row + 1},事件台账!$O$2:$O$200,1)",
            line.incident_count,
            style.integer,
        )
        _formula(
            ws["班表"],
            row,
            8,
            f"=IF(F{row + 1}>0,H{row + 1}/F{row + 1},NA())",
            _cached_rate(line.hours, line.incident_count),
            style.rate,
        )
        _write(
            ws["班表"],
            row,
            9,
            line.coverage_status,
            style.good if line.coverage_status == "有效" else style.warn,
        )
        _write(
            ws["班表"],
            row,
            10,
            " / ".join(
                f"{item.business_date.isoformat()} {item.hours:.2f}h×{item.incident_count}"
                for item in line.slices
            ),
            style.wrap,
        )
        correction = _correction_shift(report, line.shift.shift_id)
        _write(
            ws["班表"],
            row,
            11,
            "含更正：" + correction
            if correction
            else ("；".join(line.coverage.warnings) or "记录完整"),
            style.wrap,
        )
        first_day = line.slices[0].business_date if line.slices else date.today()
        target = detail_rows.get((line.shift.shift_id, first_day), 3)
        _link(ws["班表"], row, 12, f"班次明细!A{target + 1}", "明细", style)
        ws["班表"].set_row(row, 32)
        row += 1
    ws["班表"].freeze_panes(4, 0)
    ws["班表"].autofilter(3, 0, max(3, row - 1), 12)

    # -------------------------------------------------------------- daily
    _title(
        ws["日报"],
        style,
        "日报 · 按当地业务日",
        f"{report.version}　|　有效工时来自设备覆盖，事件数按物理事件编号去重",
    )
    _header(
        ws["日报"],
        style,
        3,
        [
            "业务日",
            "时区",
            "有效工时",
            "确认险情",
            "事件率(件/小时)",
            "停采工时",
            "班次",
            "覆盖证据",
            "事件证据",
            "更正/说明",
            "下钻",
        ],
    )
    _widths(ws["日报"], [12, 19, 10, 10, 14, 10, 16, 28, 24, 40, 9])
    daily_first = 4
    chart_points: List[Optional[float]] = []
    for offset, line in enumerate(report.day_lines):
        row = daily_first + offset
        _write(ws["日报"], row, 0, line.business_date.isoformat(), style.date)
        _write(ws["日报"], row, 1, line.zone, style.text)
        _formula(
            ws["日报"],
            row,
            2,
            f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$B$2:$B$200,A{row + 1},"
            f"覆盖明细!$D$2:$D$200,\"有效\")",
            _num(line.hours),
            style.hours,
        )
        _formula(
            ws["日报"],
            row,
            3,
            f"=COUNTIFS(事件台账!$D$2:$D$200,A{row + 1},事件台账!$O$2:$O$200,1)",
            line.incident_count,
            style.integer,
        )
        _formula(
            ws["日报"],
            row,
            4,
            f"=IF(C{row + 1}>0,D{row + 1}/C{row + 1},NA())",
            _cached_rate(line.hours, line.incident_count),
            style.rate,
        )
        _formula(
            ws["日报"],
            row,
            5,
            f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$B$2:$B$200,A{row + 1},"
            f"覆盖明细!$D$2:$D$200,\"停采\")",
            _num(line.stop_hours),
            style.hours,
        )
        _write(ws["日报"], row, 6, "、".join(line.shift_ids), style.text)
        _write(ws["日报"], row, 7, "、".join(line.coverage_evidence) or "无", style.wrap)
        _write(ws["日报"], row, 8, "、".join(line.event_evidence) or "无", style.wrap)
        correction = _correction_day(report, line.business_date, line.zone)
        if correction:
            note = "含更正：" + correction
        elif line.hours <= 0:
            note = "无有效观测"
        elif line.incident_count == 0:
            note = "有有效观测，零险情"
        else:
            note = "按设备覆盖内确认"
        _write(ws["日报"], row, 9, note, style.wrap)
        target = next(
            (
                detail_row
                for (shift_id, business_day), detail_row in detail_rows.items()
                if business_day == line.business_date
            ),
            3,
        )
        _link(ws["日报"], row, 10, f"班次明细!A{target + 1}", "明细", style)
        chart_points.append(_chart_rate(line.hours, line.incident_count))
        ws["日报"].set_row(row, 30)
    daily_last = daily_first + max(len(report.day_lines), 1) - 1

    chart = book.add_chart({"type": "line"})
    chart.add_series(
        {
            "name": "事件率(件/有效小时)",
            "categories": f"=日报!$A${daily_first + 1}:$A${daily_last + 1}",
            "values": f"=日报!$E${daily_first + 1}:$E${daily_last + 1}",
            "values_data": chart_points,
            "marker": {"type": "circle", "size": 8, "fill": {"color": "#C00000"}},
            "line": {"color": "#C00000", "width": 1.75},
            "data_labels": {"value": True, "num_format": RATE_FORMAT, "position": "above"},
        }
    )
    chart.show_na_as_empty_cell()
    chart.show_blanks_as("gap")
    chart.set_title({"name": "日报事件率：无观测留空，有工时零险情为 0"})
    chart.set_x_axis({"name": "当地业务日", "num_font": {"size": 9}})
    chart.set_y_axis(
        {
            "name": "件/有效小时",
            "num_format": RATE_FORMAT,
            "major_gridlines": {"visible": True},
            "min": 0,
        }
    )
    chart.set_legend({"position": "bottom"})
    chart.set_size({"width": 720, "height": 340})
    ws["日报"].insert_chart("M4", chart, {"x_offset": 8, "y_offset": 8})
    ws["日报"].merge_range(
        daily_last + 2,
        0,
        daily_last + 2,
        10,
        "读法：#N/A 图点为空（无有效观测）；0 图点为真实零险情；其余为确认事件数÷有效工时。",
        style.note,
    )
    ws["日报"].freeze_panes(4, 0)
    ws["日报"].autofilter(3, 0, daily_last, 10)
    ws["日报"].set_header(f"&L险情日报&R{report.version}")
    ws["日报"].set_footer("&C第 &P 页 / 共 &N 页")

    # -------------------------------------------------------------- corrections
    _title(
        ws["更正"],
        style,
        "更正 · 只改被点名的来源件，不改工时",
        "更正版与初版使用同一设备记录和同一物理事件清单；两版小时应完全一致",
    )
    _header(
        ws["更正"],
        style,
        3,
        ["更正编号", "物理事件", "来源件", "更正时间", "决定", "影响", "说明", "原证据"],
    )
    _widths(ws["更正"], [16, 14, 16, 20, 18, 26, 44, 46])
    if not report.applied_corrections:
        ws["更正"].merge_range(4, 0, 4, 7, "本版尚未采用更正。", style.note)
    else:
        row = 4
        for correction in report.applied_corrections:
            _write(ws["更正"], row, 0, correction.correction_id, style.text)
            _write(ws["更正"], row, 1, correction.event_id, style.text)
            _write(ws["更正"], row, 2, correction.source_id, style.text)
            _write(ws["更正"], row, 3, _local_text(correction.reported_at, zone), style.text)
            _write(ws["更正"], row, 4, correction.decision, style.good)
            _write(ws["更正"], row, 5, "仅来源件状态；有效工时不变", style.wrap)
            _write(ws["更正"], row, 6, correction.note, style.wrap)
            _write(ws["更正"], row, 7, correction.raw_reference, style.wrap)
            ws["更正"].set_row(row, 32)
            row += 1

    # -------------------------------------------------------------- sync
    window = _sync_window(report)
    sync_available = window is not None
    zone_rows: Tuple[ZoneSyncLine, ...] = ()
    evidence: Tuple[ZoneCoveragePiece, ...] = ()
    merged = None
    sync_first_local_row = 0
    sync_last_local_row = 0
    merged_row = 0
    if sync_available:
        zone_rows, merged = build_zone_sync(window, zones)
        evidence = build_sync_evidence(window, zones)

    _title(
        ws["同步报表"],
        style,
        "同步报表 · 同一实际时段，两个当地日历",
        "当地当天各查一次；合并页按物理事件编号去重，实际工时只取一次",
    )
    _widths(ws["同步报表"], [22, 12, 19, 19, 20, 20, 12, 10, 9, 34])
    row = 3
    sync_counts_row = 0
    if not sync_available:
        ws["同步报表"].merge_range(
            3,
            0,
            3,
            9,
            "本版没有完整设备覆盖的班次，同步页留空；请先补齐签到、停采、恢复记录。",
            style.warn,
        )
        ws["同步报表"].set_row(3, 30)
        for name in ("同步证据", "同步事件", "同步合并事件"):
            _title(ws[name], style, f"{name} · 空状态", "无完整设备覆盖，本页不生成同步投影或合并事件。")
            _finish(ws[name])
    else:
        headers = [
            "时区",
            "当地业务日",
            "当地开始",
            "当地结束",
            "开始(UTC)",
            "结束(UTC)",
            "有效工时",
            "确认险情",
            "事件率",
            "覆盖证据",
        ]
        for index, zone_name in enumerate(zones):
            _section(
                ws["同步报表"],
                style,
                row,
                9,
                f"{'一二三四'[index]}、{ZONE_LABELS.get(zone_name, zone_name)}当地册",
            )
            row += 1
            _header(ws["同步报表"], style, row, headers)
            row += 1
            for item in [entry for entry in zone_rows if entry.zone == zone_name]:
                if sync_first_local_row == 0:
                    sync_first_local_row = row + 1
                sync_last_local_row = row + 1
                _write(ws["同步报表"], row, 0, item.zone, style.text)
                _write(ws["同步报表"], row, 1, item.local_date.isoformat(), style.date)
                _write(ws["同步报表"], row, 2, item.local_start_text[:19], style.text)
                _write(ws["同步报表"], row, 3, item.local_end_text[:19], style.text)
                ws["同步报表"].write_datetime(row, 4, _utc(item.local_start), style.datetime_seconds)
                ws["同步报表"].write_datetime(row, 5, _utc(item.local_end), style.datetime_seconds)
                _formula(
                    ws["同步报表"],
                    row,
                    6,
                    f"=SUMIFS(同步证据!$I$2:$I$200,同步证据!$B$2:$B$200,A{row + 1},"
                    f"同步证据!$C$2:$C$200,B{row + 1},同步证据!$D$2:$D$200,\"有效\")",
                    _num(item.hours),
                    style.hours,
                )
                _formula(
                    ws["同步报表"],
                    row,
                    7,
                    f"=COUNTIFS(同步事件!$B$2:$B$200,\">=\"&E{row + 1},"
                    f"同步事件!$B$2:$B$200,\"<\"&F{row + 1},同步事件!$G$2:$G$200,1)",
                    item.event_count,
                    style.integer,
                )
                _formula(
                    ws["同步报表"],
                    row,
                    8,
                    f"=IF(G{row + 1}>0,H{row + 1}/G{row + 1},NA())",
                    _cached_rate(item.hours, item.event_count),
                    style.rate,
                )
                _write(ws["同步报表"], row, 9, "、".join(item.coverage_evidence), style.wrap)
                ws["同步报表"].set_row(row, 30)
                row += 1
            row += 1

        _section(ws["同步报表"], style, row, 9, "三、合并页（两册共享后的唯一实际视图）")
        row += 1
        merged_row = row
        _header(
            ws["同步报表"],
            style,
            row,
            [
                "窗口",
                "实际开始(UTC)",
                "实际结束(UTC)",
                "有效工时(一次)",
                "停采工时",
                "合并事件数",
                "册内事件数合计",
                "去重减少",
                "事件率",
                "覆盖证据",
            ],
        )
        row += 1
        _write(ws["同步报表"], row, 0, merged.window_id, style.text)
        ws["同步报表"].write_datetime(row, 1, _utc(merged.start), style.datetime_seconds)
        ws["同步报表"].write_datetime(row, 2, _utc(merged.end), style.datetime_seconds)
        _formula(
            ws["同步报表"],
            row,
            3,
            "=SUMIFS(同步证据!$I$2:$I$200,同步证据!$B$2:$B$200,\"(实际)\","
            "同步证据!$D$2:$D$200,\"有效\")",
            _num(merged.hours),
            style.hours,
        )
        _formula(
            ws["同步报表"],
            row,
            4,
            "=SUMIFS(同步证据!$I$2:$I$200,同步证据!$B$2:$B$200,\"(实际)\","
            "同步证据!$D$2:$D$200,\"停采\")",
            _num(merged.stop_hours),
            style.hours,
        )
        _formula(
            ws["同步报表"],
            row,
            5,
            "=COUNTA(同步合并事件!$A$5:$A$500)",
            merged.event_count,
            style.integer,
        )
        _formula(
            ws["同步报表"],
            row,
            6,
            f"=SUM($H${sync_first_local_row}:$H${sync_last_local_row})",
            merged.source_book_event_count,
            style.integer,
        )
        _formula(
            ws["同步报表"], row, 7, f"=G{row + 1}-F{row + 1}", merged.duplicates_removed, style.integer
        )
        _formula(
            ws["同步报表"],
            row,
            8,
            f"=IF(D{row + 1}>0,F{row + 1}/D{row + 1},NA())",
            _cached_rate(merged.hours, merged.event_count),
            style.rate,
        )
        _write(ws["同步报表"], row, 9, "、".join(merged.coverage_evidence), style.wrap)
        ws["同步报表"].set_row(row, 30)

        bar = book.add_chart({"type": "column"})
        bar.add_series(
            {
                "name": "册内事件数合计",
                "categories": f"=同步报表!$A${merged_row + 2}:$A${merged_row + 2}",
                "values": f"=同步报表!$G${merged_row + 2}:$G${merged_row + 2}",
                "values_data": [merged.source_book_event_count],
                "fill": {"color": "#BFBFBF"},
                "data_labels": {"value": True},
            }
        )
        bar.add_series(
            {
                "name": "合并后事件数",
                "categories": f"=同步报表!$A${merged_row + 2}:$A${merged_row + 2}",
                "values": f"=同步报表!$F${merged_row + 2}:$F${merged_row + 2}",
                "values_data": [merged.event_count],
                "fill": {"color": BLUE},
                "data_labels": {"value": True},
            }
        )
        bar.set_title({"name": "合并页只保留物理事件一次"})
        bar.set_legend({"position": "bottom"})
        bar.set_size({"width": 620, "height": 300})
        ws["同步报表"].insert_chart("L4", bar, {"x_offset": 8, "y_offset": 8})

        # sync evidence
        _title(
            ws["同步证据"],
            style,
            "同步证据 · 当地页与合并页共用一套实际区间",
            "当地行是同一实际区间的当地投影；合并行只保留一次实际区间",
        )
        _header(
            ws["同步证据"],
            style,
            3,
            [
                "窗口",
                "册别/实际",
                "当地业务日",
                "区间类型",
                "当地开始",
                "当地结束",
                "开始(UTC)",
                "结束(UTC)",
                "小时",
                "证据ID",
                "说明",
            ],
        )
        _widths(ws["同步证据"], [18, 24, 12, 9, 19, 19, 20, 20, 8, 30, 44])
        row = 4
        for piece in evidence:
            _write(ws["同步证据"], row, 0, piece.window_id, style.text)
            _write(ws["同步证据"], row, 1, piece.zone, style.text)
            _write(ws["同步证据"], row, 2, piece.local_date.isoformat(), style.date)
            label = piece.kind
            fmt = style.good if label == "有效" else style.warn
            _write(ws["同步证据"], row, 3, label, fmt)
            _write(ws["同步证据"], row, 4, _local(piece.start, piece.zone).strftime("%Y-%m-%d %H:%M"), style.text)
            _write(ws["同步证据"], row, 5, _local(piece.end, piece.zone).strftime("%Y-%m-%d %H:%M"), style.text)
            ws["同步证据"].write_datetime(row, 6, _utc(piece.start), style.datetime_seconds)
            ws["同步证据"].write_datetime(row, 7, _utc(piece.end), style.datetime_seconds)
            _formula(
                ws["同步证据"], row, 8, f"=(H{row + 1}-G{row + 1})*24", _num(piece.hours), style.hours
            )
            _write(
                ws["同步证据"],
                row,
                9,
                "、".join(item for item in (piece.start_record, piece.end_record) if item),
                style.wrap,
            )
            _write(ws["同步证据"], row, 10, "当地投影（可与其他当地册共享）", style.wrap)
            ws["同步证据"].set_row(row, 28)
            row += 1
        for kind, start, end, record_id in _actual_segments(window):
            _write(ws["同步证据"], row, 0, merged.window_id, style.text)
            _write(ws["同步证据"], row, 1, "(实际)", style.text)
            _write(ws["同步证据"], row, 2, "—", style.text)
            work = kind == "有效"
            _write(ws["同步证据"], row, 3, kind, style.good if work else style.warn)
            _write(ws["同步证据"], row, 4, "—", style.text)
            _write(ws["同步证据"], row, 5, "—", style.text)
            ws["同步证据"].write_datetime(row, 6, _utc(start), style.datetime_seconds)
            ws["同步证据"].write_datetime(row, 7, _utc(end), style.datetime_seconds)
            _formula(
                ws["同步证据"],
                row,
                8,
                f"=(H{row + 1}-G{row + 1})*24",
                _num((end - start).total_seconds() / 3600),
                style.hours,
            )
            _write(ws["同步证据"], row, 9, "、".join(merged.coverage_evidence), style.wrap)
            _write(ws["同步证据"], row, 10, "唯一实际视图：不按当地册复制", style.wrap)
            ws["同步证据"].set_row(row, 28)
            row += 1
        ws["同步证据"].freeze_panes(4, 0)
        ws["同步证据"].autofilter(3, 0, max(3, row - 1), 10)

    # sync event and merge sheets (also empty-state safe)
    if sync_available:
        _title(
            ws["同步事件"],
            style,
            "同步事件 · 每个物理事件一行",
            "同一事件可在两个当地册都出现；合并页用本表编号集合去重",
        )
        _header(
            ws["同步事件"],
            style,
            3,
            [
                "物理事件编号",
                "发生(UTC 序号)",
                "发生(UTC)",
                "发生(当地参考)",
                "摘要",
                "观测证据",
                "确认计数",
            ],
        )
        _widths(ws["同步事件"], [16, 16, 22, 24, 32, 52, 9])
        row = 4
        for event in report.events:
            _write(ws["同步事件"], row, 0, event.event_id, style.text)
            ws["同步事件"].write_datetime(row, 1, _utc(event.occurred_at), style.datetime_seconds)
            _write(ws["同步事件"], row, 2, _utc_text(event.occurred_at), style.text)
            _write(ws["同步事件"], row, 3, _local_text(event.occurred_at, zones[0]), style.text)
            _write(ws["同步事件"], row, 4, event.summary, style.wrap)
            _write(ws["同步事件"], row, 5, event.canonical_reference, style.wrap)
            _write(ws["同步事件"], row, 6, 1 if event.observed else 0, style.integer)
            ws["同步事件"].set_row(row, 30)
            row += 1
        _finish(ws["同步事件"])

        _title(
            ws["同步合并事件"],
            style,
            "同步合并事件 · 去重后的物理事件集合",
            "本表每号只一行；合并页 COUNTA 所得即唯一实际事件数",
        )
        _header(ws["同步合并事件"], style, 3, ["物理事件编号", "发生(UTC)", "摘要", "来源册"])
        _widths(ws["同步合并事件"], [16, 22, 34, 28])
        row = 4
        for event in _unique_events(zone_rows, report.events):
            _write(ws["同步合并事件"], row, 0, event.event_id, style.text)
            _write(ws["同步合并事件"], row, 1, _utc_text(event.occurred_at), style.text)
            _write(ws["同步合并事件"], row, 2, event.summary, style.wrap)
            _write(ws["同步合并事件"], row, 3, "上海册 / 加尔各答册", style.text)
            ws["同步合并事件"].set_row(row, 28)
            row += 1
        _finish(ws["同步合并事件"])

    # -------------------------------------------------------------- review
    _title(
        ws["复算"],
        style,
        "复算 · 保存值、图点、动态引用、原证据",
        "保存值与可由公式重算的值并列；差异为 0 或“一致”即通过",
    )
    _widths(ws["复算"], [18, 14, 14, 10, 12, 12, 10, 12, 12, 10, 14, 42])
    _section(ws["复算"], style, 3, 11, "一、逐日复核")
    _header(
        ws["复算"],
        style,
        4,
        [
            "业务日",
            "保存工时",
            "复算工时",
            "工时差异",
            "保存事件",
            "复算事件",
            "事件差异",
            "保存率",
            "复算率",
            "率差异",
            "图点",
            "说明",
        ],
    )
    row = 5
    for index, line in enumerate(report.day_lines):
        daily_row = daily_first + index
        _write(ws["复算"], row, 0, line.business_date.isoformat(), style.date)
        _formula(ws["复算"], row, 1, f"=日报!C{daily_row + 1}", _num(line.hours), style.hours)
        _formula(
            ws["复算"],
            row,
            2,
            f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$B$2:$B$200,A{row + 1},"
            f"覆盖明细!$D$2:$D$200,\"有效\")",
            _num(line.hours),
            style.hours,
        )
        _formula(ws["复算"], row, 3, f"=B{row + 1}-C{row + 1}", 0, style.hours)
        _formula(ws["复算"], row, 4, f"=日报!D{daily_row + 1}", line.incident_count, style.integer)
        _formula(
            ws["复算"],
            row,
            5,
            f"=COUNTIFS(事件台账!$D$2:$D$200,A{row + 1},事件台账!$O$2:$O$200,1)",
            line.incident_count,
            style.integer,
        )
        _formula(ws["复算"], row, 6, f"=E{row + 1}-F{row + 1}", 0, style.integer)
        _formula(
            ws["复算"], row, 7, f"=日报!E{daily_row + 1}", _cached_rate(line.hours, line.incident_count), style.rate
        )
        _formula(
            ws["复算"],
            row,
            8,
            f"=IF(C{row + 1}>0,F{row + 1}/C{row + 1},NA())",
            _cached_rate(line.hours, line.incident_count),
            style.rate,
        )
        _formula(
            ws["复算"],
            row,
            9,
            f"=IF(OR(ISNA(H{row + 1}),ISNA(I{row + 1})),\"无率可比\","
            f"IF(ABS(H{row + 1}-I{row + 1})<0.0000001,\"一致\",H{row + 1}-I{row + 1}))",
            "一致" if line.hours > 0 else "无率可比",
            style.text,
        )
        if line.hours <= 0:
            _write(ws["复算"], row, 10, "空白", style.warn)
            explanation = "无有效观测：率为 #N/A，图点不写 numCache。"
        elif line.incident_count == 0:
            _write(ws["复算"], row, 10, 0, style.good)
            explanation = "有工时且零险情：保存率与图点均为 0。"
        else:
            _write(ws["复算"], row, 10, _num(line.incident_count / line.hours), style.rate)
            explanation = "有工时且有险情：保存率与图点均为确认事件数÷有效工时。"
        _write(ws["复算"], row, 11, explanation, style.wrap)
        ws["复算"].set_row(row, 30)
        row += 1

    row += 1
    _section(ws["复算"], style, row, 11, "二、逐班复核（跨零点仍只算一班）")
    row += 1
    _header(
        ws["复算"],
        style,
        row,
        [
            "班次",
            "保存工时",
            "复算工时",
            "工时差异",
            "保存事件",
            "复算事件",
            "事件差异",
            "保存率",
            "复算率",
            "率差异",
            "状态",
            "备注",
        ],
    )
    row += 1
    for line in report.shift_lines:
        shift_row = shift_rows[line.shift.shift_id]
        _write(ws["复算"], row, 0, line.shift.shift_id, style.text)
        _formula(ws["复算"], row, 1, f"=班表!F{shift_row + 1}", _num(line.hours), style.hours)
        _formula(
            ws["复算"],
            row,
            2,
            f"=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$A$2:$A$200,A{row + 1},"
            f"覆盖明细!$D$2:$D$200,\"有效\")",
            _num(line.hours),
            style.hours,
        )
        _formula(ws["复算"], row, 3, f"=B{row + 1}-C{row + 1}", 0, style.hours)
        _formula(ws["复算"], row, 4, f"=班表!H{shift_row + 1}", line.incident_count, style.integer)
        _formula(
            ws["复算"],
            row,
            5,
            f"=COUNTIFS(事件台账!$E$2:$E$200,A{row + 1},事件台账!$O$2:$O$200,1)",
            line.incident_count,
            style.integer,
        )
        _formula(ws["复算"], row, 6, f"=E{row + 1}-F{row + 1}", 0, style.integer)
        _formula(ws["复算"], row, 7, f"=班表!I{shift_row + 1}", _cached_rate(line.hours, line.incident_count), style.rate)
        _formula(
            ws["复算"],
            row,
            8,
            f"=IF(C{row + 1}>0,F{row + 1}/C{row + 1},NA())",
            _cached_rate(line.hours, line.incident_count),
            style.rate,
        )
        _formula(
            ws["复算"],
            row,
            9,
            f"=IF(OR(ISNA(H{row + 1}),ISNA(I{row + 1})),\"无率可比\","
            f"IF(ABS(H{row + 1}-I{row + 1})<0.0000001,\"一致\",H{row + 1}-I{row + 1}))",
            "一致" if line.hours > 0 else "无率可比",
            style.text,
        )
        _write(ws["复算"], row, 10, line.coverage_status, style.text)
        _write(
            ws["复算"],
            row,
            11,
            _correction_shift(report, line.shift.shift_id)
            or ("；".join(line.coverage.warnings) or "记录完整"),
            style.wrap,
        )
        ws["复算"].set_row(row, 30)
        row += 1

    row += 1
    _section(ws["复算"], style, row, 11, "三、图点复核")
    row += 1
    _header(
        ws["复算"],
        style,
        row,
        ["序号", "业务日", "源单元格", "保存率缓存", "图点缓存", "说明", "", "", "", "", "", "复算动作"],
    )
    row += 1
    for index, line in enumerate(report.day_lines):
        daily_row = daily_first + index
        point = chart_points[index]
        _write(ws["复算"], row, 0, index + 1, style.integer)
        _write(ws["复算"], row, 1, line.business_date.isoformat(), style.date)
        _write(ws["复算"], row, 2, f"日报!E{daily_row + 1}", style.text)
        _write(ws["复算"], row, 3, str(_cached_rate(line.hours, line.incident_count)), style.text)
        if point is None:
            _write(ws["复算"], row, 4, "（该点省略）", style.warn)
            chart_note = "numCache 不写该点，图上为空"
        else:
            _write(ws["复算"], row, 4, point, style.rate)
            chart_note = "numCache 写入该点"
        ws["复算"].merge_range(row, 5, row, 10, chart_note, style.wrap)
        _write(
            ws["复算"],
            row,
            11,
            "打开 chart1.xml，逐点核对 ptCount 与 idx" if point is None
            else "打开 chart1.xml，核对 idx 与 E 列数值",
            style.wrap,
        )
        ws["复算"].set_row(row, 30)
        row += 1

    row += 1
    _section(ws["复算"], style, row, 11, "四、动态引用与命名公式")
    row += 1
    _header(ws["复算"], style, row, ["名称", "定义/公式", "", "", "", "", "", "", "", "", "", "用途"])
    row += 1
    for name, formula, purpose in [
        ("日_首日", "=日报!$A$5", "动态引用：首个业务日"),
        ("日_首工时", "=日报!$C$5", "动态引用：首日有效工时"),
        ("班_首班", "=班表!$A$5", "动态引用：首个班次编号"),
        ("班_首工时", "=班表!$F$5", "动态引用：首班有效工时"),
        ("总_有效工时", "=SUM(班表!$F$5:$F$100)", "班表工时求和"),
        ("总_事件率", "=IF(总_有效工时>0,SUM(班表!$H$5:$H$100)/总_有效工时,NA())", "总事件率，零观测为 #N/A"),
        ("日_工时规则", 'SUMIFS(覆盖明细!I,覆盖明细!B,业务日,覆盖明细!D,"有效")', "日报工时来源"),
        ("日_事件规则", "COUNTIFS(事件台账!D,业务日,事件台账!O,1)", "日报事件来源（按物理事件）"),
        ("同步_合并事件", "COUNTA(同步合并事件!A)", "合并页事件数（编号集合）"),
    ]:
        _write(ws["复算"], row, 0, name, style.key)
        ws["复算"].merge_range(row, 1, row, 10, formula, style.wrap)
        _write(ws["复算"], row, 11, purpose, style.wrap)
        ws["复算"].set_row(row, 28)
        row += 1

    row += 1
    _section(ws["复算"], style, row, 11, "五、原证据下钻")
    row += 1
    for label, target, purpose in [
        ("设备记录", "设备记录!A1", "签到/停采/恢复原记录"),
        ("覆盖明细", "覆盖明细!A1", "有效/停采区间及起止记录编号"),
        ("事件台账", "事件台账!A1", "物理事件真正时间与重复件状态"),
        ("原件", "原件!A1", "每份来源件的声称时间、类型与更正"),
        ("同步证据", "同步证据!A1", "当地投影与唯一实际区间"),
    ]:
        _write(ws["复算"], row, 0, label, style.key)
        _link(ws["复算"], row, 1, target, "打开", style)
        ws["复算"].merge_range(row, 2, row, 11, purpose, style.wrap)
        row += 1

    # -------------------------------------------------------------- cover
    _title(
        ws["导读"],
        style,
        "险情班表与日报 · 可复查成品",
        f"{report.version}　|　生成日期 2026-12-10　|　时间按当地与 UTC 双列，图表可复算",
    )
    _widths(ws["导读"], [26, 16, 16, 12, 44])
    _section(ws["导读"], style, 3, 4, "一、本版结论（保存值与动态引用并列）")
    _header(ws["导读"], style, 4, ["项目", "保存值", "动态引用", "差异", "说明"])

    _write(ws["导读"], 5, 0, "有效工时（小时）", style.text)
    _formula(ws["导读"], 5, 1, "=SUM(班表!$F$5:$F$100)", _num(report.total_hours()), style.hours)
    _formula(ws["导读"], 5, 2, "=SUM(班表!$F$5:$F$100)", _num(report.total_hours()), style.hours)
    _formula(ws["导读"], 5, 3, "=B6-C6", 0, style.hours)
    _write(ws["导读"], 5, 4, "班表有效工时求和；与覆盖明细同源", style.wrap)

    _write(ws["导读"], 6, 0, "确认险情（件）", style.text)
    _formula(ws["导读"], 6, 1, "=SUM(班表!$H$5:$H$100)", report.total_confirmed(), style.integer)
    _formula(ws["导读"], 6, 2, "=SUM(班表!$H$5:$H$100)", report.total_confirmed(), style.integer)
    _formula(ws["导读"], 6, 3, "=B7-C7", 0, style.integer)
    _write(ws["导读"], 6, 4, "按物理事件编号去重；重复原件不新增件数", style.wrap)

    _write(ws["导读"], 7, 0, "事件率（件/有效小时）", style.text)
    rate_value = _cached_rate(report.total_hours(), report.total_confirmed())
    _formula(ws["导读"], 7, 1, "=IF(B6>0,B7/B6,NA())", rate_value, style.rate)
    _formula(ws["导读"], 7, 2, "=IF(B6>0,B7/B6,NA())", rate_value, style.rate)
    _formula(
        ws["导读"],
        7,
        3,
        "=IF(ISNA(B8),\"无观测\",IF(ABS(B8-C8)<0.0000001,0,B8-C8))",
        0,
        style.text,
    )
    _write(ws["导读"], 7, 4, "无有效观测为空白；有工时零险情为 0", style.wrap)

    _write(ws["导读"], 8, 0, "停采工时（小时）", style.text)
    stop_hours = sum(line.stop_hours for line in report.shift_lines)
    _formula(ws["导读"], 8, 1, "=SUM(班表!$G$5:$G$100)", _num(stop_hours), style.hours)
    _formula(ws["导读"], 8, 2, "=SUM(班表!$G$5:$G$100)", _num(stop_hours), style.hours)
    _formula(ws["导读"], 8, 3, "=B9-C9", 0, style.hours)
    _write(ws["导读"], 8, 4, "停采不是缺勤；停采时段不计有效工时", style.wrap)

    _write(ws["导读"], 9, 0, "待核险情（件）", style.text)
    _write(ws["导读"], 9, 1, len(report.pending_events), style.integer)
    _write(ws["导读"], 9, 2, "事件台账状态=待核", style.text)
    _write(ws["导读"], 9, 3, "见台账", style.text)
    _write(ws["导读"], 9, 4, "口头说明无观测佐证时列待核，不进入确认件数", style.wrap)

    _section(ws["导读"], style, 11, 4, "二、口径（与表内公式一致）")
    for offset, text in enumerate(
        [
            "1. 有效观测只取设备完整记录：签到/恢复进入有效观测，停采退出，恢复后重新进入。",
            "2. 夜班 22:00–次日 02:00 是一个班次；日报按当地业务日拆行时，午夜两边各自可核覆盖与原证据。",
            "3. 险情按物理事件编号和真正发生时间入班；同一编号的重复原件只留一份主原件，不重复记事件。",
            "4. 日报有效工时 = 覆盖明细有效区间按业务日求和；事件数 = 事件台账该日确认计数。",
            "5. 事件率 = 确认事件数 ÷ 有效工时；无有效观测为空白，有工时但零险情为 0。",
            "6. 更正只改被点名来源件状态，不新增物理事件、不改工时；班表与日报由同一快照重建。",
            "7. 同步报表同一实际时段按当地日历各查一次；合并页按物理事件编号去重，实际工时只取一次。",
        ]
    ):
        row = 12 + offset
        ws["导读"].merge_range(row, 0, row, 4, text, style.note)
        ws["导读"].set_row(row, 30)

    _section(ws["导读"], style, 21, 4, "三、页面索引（可点击）")
    for offset, (label, target, purpose) in enumerate(
        [
            ("日报", "日报!A1", "按业务日的有效工时、事件数、事件率与图点"),
            ("班表", "班表!A1", "每个物理班次一行，含日期下钻"),
            ("班次明细", "班次明细!A1", "班次 × 当地业务日的覆盖与事件"),
            ("覆盖明细", "覆盖明细!A1", "设备记录还原的有效/停采区间"),
            ("事件台账", "事件台账!A1", "物理事件真正时间、状态与重复件"),
            ("原件", "原件!A1", "每份来源件的声称时间与更正状态"),
            ("设备记录", "设备记录!A1", "签到、停采、恢复原记录"),
            ("更正", "更正!A1", "本版采用的更正"),
            ("同步报表", "同步报表!A1", "上海与加尔各答两册及合并页"),
            ("同步证据", "同步证据!A1", "当地投影与唯一实际区间"),
            ("复算", "复算!A1", "保存值、图点、动态引用与原证据复核"),
        ]
    ):
        row = 22 + offset
        _write(ws["导读"], row, 0, label, style.text)
        _link(ws["导读"], row, 1, target, "打开", style)
        ws["导读"].merge_range(row, 2, row, 4, purpose, style.wrap)

    # -------------------------------------------------------------- names and finish
    for sheet in book.worksheets():
        _finish(sheet)
    book.define_name("日_首日", "=日报!$A$5")
    book.define_name("日_首工时", "=日报!$C$5")
    book.define_name("班_首班", "=班表!$A$5")
    book.define_name("班_首工时", "=班表!$F$5")
    book.define_name("总_有效工时", "=SUM(班表!$F$5:$F$100)")
    book.define_name(
        "总_事件率", "=IF(总_有效工时>0,SUM(班表!$H$5:$H$100)/总_有效工时,NA())"
    )
    book.define_name(
        "日_工时规则",
        '=SUMIFS(覆盖明细!$I$2:$I$200,覆盖明细!$B$2:$B$200,日报!$A$5,覆盖明细!$D$2:$D$200,"有效")',
    )
    book.define_name(
        "日_事件规则",
        "=COUNTIFS(事件台账!$D$2:$D$200,日报!$A$5,事件台账!$O$2:$O$200,1)",
    )
    book.define_name("同步_合并事件", "=COUNTA(同步合并事件!$A$5:$A$500)")

    ws["导读"].activate()
    book.close()

    return {
        "filename": filename,
        "sheets": sheet_names,
        "chart_points": chart_points,
        "sync_local_dates": [
            {"zone": item.zone, "date": item.local_date.isoformat()} for item in zone_rows
        ],
        "merged_events": list(merged.event_ids) if merged else [],
        "sync_available": sync_available,
    }
