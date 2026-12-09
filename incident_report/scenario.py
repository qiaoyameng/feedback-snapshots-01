"""Concrete evidence and scenarios for the shift/daily report demonstration."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Dict, List, Sequence, Tuple
from zoneinfo import ZoneInfo

from .model import (
    Correction,
    DeviceRecord,
    DeviceState,
    IncidentSubmission,
    PhysicalEvent,
    Report,
    ReportPeriod,
    SyncWindow,
    WorkShift,
    build_report,
    build_zone_sync,
    local_date,
)


SHANGHAI = "Asia/Shanghai"
KOLKATA = "Asia/Kolkata"


def _at(zone: str, year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(zone))


def _utc(zone: str, year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return _at(zone, year, month, day, hour, minute).astimezone(ZoneInfo("UTC"))


def night_shift(day: date) -> WorkShift:
    """A 22:00–next-day 02:00 shift in the Shanghai business calendar."""
    start = _at(SHANGHAI, day.year, day.month, day.day, 22, 0)
    end = start + timedelta(hours=4)
    return WorkShift(
        shift_id=f"{day.isoformat()}-N",
        zone=SHANGHAI,
        start=start,
        end=end,
        nominal_start=time(22, 0),
        nominal_end=time(2, 0),
    )


def scenario_records() -> Tuple[WorkShift, Tuple[DeviceRecord, ...]]:
    """The 2026-12-08 night shift and its three complete device records."""
    shift = night_shift(date(2026, 12, 8))
    records = (
        DeviceRecord(
            record_id="DEV-1208-001",
            at=shift.start,
            state=DeviceState.RUNNING,
            action="签到",
            raw_reference="原件：设备日志 2026-12-08 第 1 页（签到 22:00）",
            remark="值班设备开始连续观测",
        ),
        DeviceRecord(
            record_id="DEV-1208-002",
            at=_at(SHANGHAI, 2026, 12, 8, 23, 30),
            state=DeviceState.STOPPED,
            action="停采",
            raw_reference="原件：设备日志 2026-12-08 第 1 页（停采 23:30）",
            remark="计划停采，直到次日 00:30",
        ),
        DeviceRecord(
            record_id="DEV-1209-003",
            at=_at(SHANGHAI, 2026, 12, 9, 0, 30),
            state=DeviceState.RUNNING,
            action="恢复",
            raw_reference="原件：设备日志 2026-12-09 第 1 页（恢复 00:30）",
            remark="设备恢复连续观测",
        ),
    )
    return shift, records


def scenario_events() -> Tuple[PhysicalEvent, ...]:
    """Three physical events around the night shift.

    EV-1208-001 occurred at 22:30 and has a duplicate paper copy.
    EV-1209-003 occurred at 00:40, inside the device-covered recovery interval.
    EV-1209-002 is the midnight oral statement: a real report, but with no
    observational evidence, so it stays pending even though 00:00 is a stopped
    interval in any event.
    """
    return (
        PhysicalEvent(
            event_id="EV-1208-001",
            occurred_at=_at(SHANGHAI, 2026, 12, 8, 22, 30),
            summary="2 号皮带机异响停机",
            severity="较大",
            canonical_reference="原件：险情单 XQ-1208-A（22:30）",
        ),
        PhysicalEvent(
            event_id="EV-1209-003",
            occurred_at=_at(SHANGHAI, 2026, 12, 9, 0, 40),
            summary="恢复后主电机温升报警",
            severity="一般",
            canonical_reference="原件：险情单 XQ-1209-C（00:40）",
        ),
        PhysicalEvent(
            event_id="EV-1209-002",
            occurred_at=_at(SHANGHAI, 2026, 12, 9, 0, 0),
            summary="午夜口头说明的短暂异响",
            severity="一般",
            canonical_reference="口头说明：值班记录本 2026-12-09（无观测佐证）",
            observed=False,
        ),
    )


def scenario_submissions() -> Tuple[IncidentSubmission, ...]:
    """Source copies: two originals, two duplicates, one oral-only statement.

    XQ-1208-B copies EV-1208-001 but mistakenly retypes the time as 00:40.
    XQ-1209-D copies EV-1209-003 and correctly records 00:40, but is a second
    paper copy of the same physical event.  The midnight oral note is its own
    source, without a physical-event paper trail.
    """
    return (
        IncidentSubmission(
            source_id="SUB-XQ-1208-A",
            event_id="EV-1208-001",
            submitted_at=_at(SHANGHAI, 2026, 12, 8, 23, 5),
            claimed_at=_at(SHANGHAI, 2026, 12, 8, 22, 30),
            raw_reference="原件：险情单 XQ-1208-A（事件 22:30，23:05 报送）",
            kind="original",
            remark="首份险情单，物理事件 22:30",
        ),
        IncidentSubmission(
            source_id="SUB-XQ-1208-B",
            event_id="EV-1208-001",
            submitted_at=_at(SHANGHAI, 2026, 12, 9, 0, 55),
            claimed_at=_at(SHANGHAI, 2026, 12, 9, 0, 40),
            raw_reference="重复件：险情单 XQ-1208-B（误填 00:40，00:55 报送）",
            kind="duplicate",
            remark="同一物理事件的重复报送，抄写时误填时间",
        ),
        IncidentSubmission(
            source_id="SUB-XQ-1209-C",
            event_id="EV-1209-003",
            submitted_at=_at(SHANGHAI, 2026, 12, 9, 0, 50),
            claimed_at=_at(SHANGHAI, 2026, 12, 9, 0, 40),
            raw_reference="原件：险情单 XQ-1209-C（事件 00:40，00:50 报送）",
            kind="original",
            remark="恢复后主电机温升报警",
        ),
        IncidentSubmission(
            source_id="SUB-XQ-1209-D",
            event_id="EV-1209-003",
            submitted_at=_at(SHANGHAI, 2026, 12, 9, 1, 10),
            claimed_at=_at(SHANGHAI, 2026, 12, 9, 0, 40),
            raw_reference="重复件：险情单 XQ-1209-D（事件 00:40，01:10 报送）",
            kind="duplicate",
            remark="XQ-1209-C 的第二份纸质副本",
        ),
        IncidentSubmission(
            source_id="SUB-ORAL-1209",
            event_id="EV-1209-002",
            submitted_at=_at(SHANGHAI, 2026, 12, 9, 0, 5),
            claimed_at=_at(SHANGHAI, 2026, 12, 9, 0, 0),
            raw_reference="口头说明：值班记录本 2026-12-09 00:05，无设备观测佐证",
            kind="oral",
            remark="午夜口头说明，列待核",
        ),
    )


def recorrection() -> Correction:
    """A later correction confirming only the duplicate copy.

    Worked hours are untouched; the affected shift and daily report must both
    pick up the new evidence status.
    """
    return Correction(
        correction_id="COR-1210-001",
        event_id="EV-1208-001",
        source_id="SUB-XQ-1208-B",
        reported_at=_at(SHANGHAI, 2026, 12, 10, 9, 0),
        decision="确认重复报送",
        note="仅确认 XQ-1208-B 为同一物理事件的重复件；工时与事件数不变",
        raw_reference="更正单 GZ-1210-001（2026-12-10 09:00）",
    )


def normal_new_shift(
    day: date = date(2026, 12, 9), event_at: Optional[time] = None
) -> Tuple[WorkShift, Tuple[DeviceRecord, ...], PhysicalEvent]:
    """A normal, cleanly covered night shift appended to the same report."""
    shift = night_shift(day)
    records = (
        DeviceRecord(
            record_id=f"DEV-{day:%m%d}-101",
            at=shift.start,
            state=DeviceState.RUNNING,
            action="签到",
            raw_reference=f"原件：设备日志 {day.isoformat()} 签到 22:00",
        ),
        DeviceRecord(
            record_id=f"DEV-{day:%m%d}-102",
            at=shift.end,
            state=DeviceState.STOPPED,
            action="停采",
            raw_reference=f"原件：设备日志 {day.isoformat()} 交接停采 02:00",
        ),
    )
    at = event_at or time(0, 10)
    event = PhysicalEvent(
        event_id=f"EV-{day:%m%d}-010",
        occurred_at=datetime.combine(
            day + timedelta(days=1) if at < time(12) else day,
            at,
            tzinfo=ZoneInfo(SHANGHAI),
        ),
        summary="正常新班内的单点报警",
        severity="一般",
        canonical_reference=f"原件：险情单 XQ-{day:%m%d}-C",
    )
    return shift, records, event


def initial_report() -> Report:
    shift, records = scenario_records()
    return build_report(
        version="初版（2026-12-10 08:00 前）",
        shifts=(shift,),
        device_records=records,
        events=scenario_events(),
        submissions=scenario_submissions(),
        applied_corrections=(),
    )


def corrected_report() -> Report:
    shift, records = scenario_records()
    correction = recorrection()
    report = build_report(
        version="更正版（2026-12-10 09:00 后）",
        shifts=(shift,),
        device_records=records,
        events=scenario_events(),
        submissions=scenario_submissions(),
        corrections=(correction,),
        applied_corrections=(correction,),
    )
    return report


def appended_report() -> Report:
    """Initial scenario plus a normal new shift, rebuilt from one snapshot."""
    shift, records = scenario_records()
    new_shift, new_records, new_event = normal_new_shift()
    return build_report(
        version="应用新班后（含 2026-12-09 正常班）",
        shifts=(shift, new_shift),
        device_records=records + new_records,
        events=scenario_events() + (new_event,),
        submissions=scenario_submissions()
        + (
            IncidentSubmission(
                source_id=f"SUB-{new_event.event_id}",
                event_id=new_event.event_id,
                submitted_at=new_event.occurred_at + timedelta(minutes=25),
                claimed_at=new_event.occurred_at,
                raw_reference=f"原件：险情单 XQ-{new_event.event_id}（{new_event.occurred_at:%H:%M}）",
                kind="original",
            ),
        ),
        applied_corrections=(),
    )


SYNC_START = _utc(SHANGHAI, 2026, 12, 8, 22, 0)
SYNC_END = _utc(SHANGHAI, 2026, 12, 9, 2, 0)


def sync_window() -> SyncWindow:
    """One actual observation window visible on two local calendars.

    The window is the real instant range 2026-12-08 22:00+08 through
    2026-12-09 02:00+08.  It is 19:30–23:30 on Kolkata's 8th, and
    22:00–02:00 on Shanghai's 8th/9th.  The two local pages therefore show
    different local dates, but the merged page carries the same event once.
    """
    shift, records = scenario_records()
    window = SyncWindow(
        window_id="SYNC-1208-N",
        start=shift.start.astimezone(ZoneInfo("UTC")),
        end=shift.end.astimezone(ZoneInfo("UTC")),
        records=records,
        events=scenario_events(),
    )
    return window


def sync_rows() -> Tuple[List, object]:
    zones = (SHANGHAI, KOLKATA)
    return build_zone_sync(sync_window(), zones)


def sync_periods(window: SyncWindow, zones: Sequence[str]) -> List[ReportPeriod]:
    rows = []
    for zone in zones:
        dates = sorted(
            {
                local_date(window.start.astimezone(ZoneInfo(zone)), zone),
                local_date(
                    (window.end - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)),
                    zone,
                ),
            }
        )
        rows.append(ReportPeriod(zone=zone, dates=tuple(dates)))
    return rows


def report_date_summary(report: Report) -> Dict[str, object]:
    """Small serialisable summary used by tests and the command line."""
    return {
        "version": report.version,
        "hours": report.total_hours(),
        "confirmed": report.total_confirmed(),
        "pending": len(report.pending_events),
        "days": [
            {
                "date": row.business_date.isoformat(),
                "zone": row.zone,
                "hours": row.hours,
                "events": row.incident_count,
            }
            for row in report.day_lines
        ],
        "shifts": [
            {
                "shift": line.shift.shift_id,
                "hours": line.hours,
                "events": line.incident_count,
                "status": line.coverage_status,
            }
            for line in report.shift_lines
        ],
    }


def boundary_reports() -> Dict[str, Report]:
    """Two small boundary reports used to verify chart blank-vs-zero behavior.

    ``no_observation`` has a shift with no device records, so there is no
    effective hour and the chart point must be blank.  ``zero_incidents`` has a
    complete 4-hour shift with no incidents, so its point must be exactly 0.
    """
    from .model import build_report

    empty_day = date(2026, 12, 10)
    empty_shift = night_shift(empty_day)
    empty_event = PhysicalEvent(
        event_id="EV-EMPTY-001",
        occurred_at=datetime.combine(
            empty_day, time(22, 30), tzinfo=ZoneInfo(SHANGHAI)
        ),
        summary="无设备观测时的险情申报",
        canonical_reference="口头：无观测佐证",
        observed=False,
    )
    no_observation = build_report(
        version="边界：无有效观测",
        shifts=(empty_shift,),
        device_records=(),
        events=(empty_event,),
        submissions=(
            IncidentSubmission(
                source_id="SUB-EMPTY-001",
                event_id=empty_event.event_id,
                submitted_at=empty_event.occurred_at,
                claimed_at=empty_event.occurred_at,
                raw_reference="口头：无观测佐证",
                kind="oral",
            ),
        ),
    )

    zero_day = date(2026, 12, 11)
    zero_shift, zero_records, _ = normal_new_shift(zero_day, event_at=time(22, 30))
    # Replace the normal shift's sample event with none at all.
    zero_report = build_report(
        version="边界：有工时、零险情",
        shifts=(zero_shift,),
        device_records=zero_records,
        events=(),
        submissions=(),
    )
    return {"no_observation": no_observation, "zero_incidents": zero_report}
