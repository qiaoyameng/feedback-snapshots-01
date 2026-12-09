"""Coverage and incident calculations for the shift and daily audit workbooks.

The central rule in this module is that a shift is not a pair of clock times
that happens to cross midnight.  A shift is an interval authorised by a set of
device records.  The records are applied in timestamp order and coverage only
exists while the device is in the "running" state.  Consequently:

* a night shift crossing midnight is still one shift;
* an interval inside an explicit device stop is not worked time;
* a later recovery record re-opens the same shift rather than starting a new
  one; and
* an event without complete coverage evidence is pending, not confirmed.

Physical incidents and source submissions are deliberately separate.  One
physical event can have several paper copies.  Reporting always counts the
physical event once, at its true occurrence time.  A correction can confirm a
duplicate copy without creating another event or changing worked hours.

All instants are timezone aware.  A ``WorkShift`` has a local business timezone.
A ``SyncWindow`` has no local date of its own; the same actual window is
reported separately in each requested local calendar and merged by physical
event id.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo


class DeviceState(Enum):
    """The state explicitly established by a device record."""

    RUNNING = "running"
    STOPPED = "stopped"


@dataclass(frozen=True)
class DeviceRecord:
    """A complete, timestamped device record.

    ``record_id`` is the evidence identifier.  ``raw_reference`` points back to
    the original row/document so an auditor can trace every derived number.
    """

    record_id: str
    at: datetime
    state: DeviceState
    action: str
    raw_reference: str
    remark: str = ""

    def __post_init__(self):
        if self.at.tzinfo is None or self.at.utcoffset() is None:
            raise ValueError("Device records must be timezone aware")
        if not self.record_id:
            raise ValueError("Device records need an evidence id")


@dataclass(frozen=True)
class WorkShift:
    """One physical shift, independent of any local calendar.

    ``zone`` is the local business timezone in which the shift is scheduled.
    ``start`` and ``end`` are instants.  The nominal window is used only to
    bound evidence; worked time is always derived from device records.
    """

    shift_id: str
    zone: str
    start: datetime
    end: datetime
    nominal_start: time = time(22, 0)
    nominal_end: time = time(2, 0)

    def __post_init__(self):
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("Shift bounds must be timezone aware")
        if self.end <= self.start:
            raise ValueError("Shift end must follow start")
        if self.shift_id == "":
            raise ValueError("Shift id is required")

    @property
    def local_zone(self) -> ZoneInfo:
        return ZoneInfo(self.zone)

    @property
    def crosses_local_midnight(self) -> bool:
        """True when the actual interval touches more than one local date."""
        return len(local_dates(self.start, self.end, self.zone)) > 1


@dataclass(frozen=True)
class PhysicalEvent:
    """A real incident, keyed by its physical-event number.

    ``occurred_at`` is the true occurrence instant.  It is not inferred from a
    duplicate copy's retyped time.  ``observed`` says whether the incident
    itself has observational evidence.  An oral statement can describe a real
    event, but if nothing independently observed it the event stays pending
    even when the device happened to be running at the claimed clock time.
    """

    event_id: str
    occurred_at: datetime
    summary: str
    severity: str = "一般"
    canonical_reference: str = ""
    observed: bool = True

    def __post_init__(self):
        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("Event time must be timezone aware")
        if not self.event_id:
            raise ValueError("Physical event id is required")


@dataclass(frozen=True)
class IncidentSubmission:
    """One paper/electronic copy of an incident report.

    ``kind`` is ``original``, ``duplicate`` or ``oral``.  Several submissions
    may point at one physical event.  ``claimed_at`` records what the paper
    says, which may differ from the true event time.
    """

    source_id: str
    event_id: str
    submitted_at: datetime
    claimed_at: datetime
    raw_reference: str
    kind: str = "original"
    remark: str = ""

    def __post_init__(self):
        if self.submitted_at.tzinfo is None or self.submitted_at.utcoffset() is None:
            raise ValueError("Submission time must be timezone aware")
        if self.claimed_at.tzinfo is None or self.claimed_at.utcoffset() is None:
            raise ValueError("Claimed incident time must be timezone aware")
        if not self.source_id:
            raise ValueError("Source submission needs an id")


@dataclass(frozen=True)
class Correction:
    """A later correction to one source submission.

    Corrections confirm which paper copy is the duplicate of a physical event.
    They do not create a second physical event and never alter worked hours.
    """

    correction_id: str
    event_id: str
    source_id: str
    reported_at: datetime
    decision: str
    note: str
    raw_reference: str

    def __post_init__(self):
        if self.reported_at.tzinfo is None or self.reported_at.utcoffset() is None:
            raise ValueError("Correction time must be timezone aware")


@dataclass(frozen=True)
class CoverageSegment:
    start: datetime
    end: datetime
    start_record: str
    end_record: Optional[str]
    kind: str = "worked"

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600.0


@dataclass
class Coverage:
    """The worked/stopped intervals reconstructed from device evidence."""

    shift: WorkShift
    records: Tuple[DeviceRecord, ...]
    segments: Tuple[CoverageSegment, ...]
    stopped: Tuple[CoverageSegment, ...]
    warnings: Tuple[str, ...] = ()
    complete: bool = False

    @property
    def hours(self) -> float:
        return sum(segment.hours for segment in self.segments)

    @property
    def stop_hours(self) -> float:
        return sum(segment.hours for segment in self.stopped)

    @property
    def effective_hours(self) -> float:
        """Provable worked hours; incomplete evidence proves nothing."""
        return self.hours if self.complete else 0.0

    def covers(self, at: datetime) -> bool:
        return any(segment.start <= at < segment.end for segment in self.segments)

    def stopped_at(self, at: datetime) -> bool:
        return any(segment.start <= at < segment.end for segment in self.stopped)

    @property
    def status(self) -> str:
        return "有效" if self.complete else "待核"

    @property
    def evidence_status(self) -> str:
        if not self.records:
            return "无记录"
        if not self.complete:
            return "记录不完整"
        return "完整"


@dataclass
class EventLine:
    """A physical incident assigned to one shift and one local work date."""

    event: PhysicalEvent
    shift: WorkShift
    business_date: date
    confirmed: bool
    reason: str
    primary_source_id: str
    source_count: int
    duplicate_confirmed: bool = False
    correction_note: str = ""


@dataclass
class DayLine:
    """A daily, zone-local coverage row, potentially midnight-split."""

    business_date: date
    zone: str
    hours: float
    stop_hours: float
    incident_count: int
    shift_ids: Tuple[str, ...]
    segment_text: str
    coverage_evidence: Tuple[str, ...]
    event_evidence: Tuple[str, ...]


@dataclass
class ShiftLine:
    """One row per physical shift, with local day slices for drill-down."""

    shift: WorkShift
    hours: float
    stop_hours: float
    incident_count: int
    slices: Tuple[DayLine, ...]
    coverage: Coverage
    coverage_status: str


@dataclass
class ReportPeriod:
    """A reporting calendar: one zone plus one or more local business dates."""

    zone: str
    dates: Tuple[date, ...]

    @property
    def label(self) -> str:
        if not self.dates:
            return ""
        if len(self.dates) == 1:
            return self.dates[0].isoformat()
        return f"{self.dates[0].isoformat()}–{self.dates[-1].isoformat()}"


@dataclass
class Report:
    """A fully derived, immutable snapshot used by every output page."""

    version: str
    applied_corrections: Tuple[Correction, ...]
    shifts: Tuple[WorkShift, ...]
    events: Tuple[PhysicalEvent, ...]
    submissions: Tuple[IncidentSubmission, ...]
    coverages: Dict[str, Coverage]
    event_lines: Tuple[EventLine, ...]
    shift_lines: Tuple[ShiftLine, ...]
    day_lines: Tuple[DayLine, ...]
    periods: Tuple[ReportPeriod, ...]
    warnings: Tuple[str, ...]

    @property
    def pending_events(self) -> Tuple[EventLine, ...]:
        return tuple(line for line in self.event_lines if not line.confirmed)

    @property
    def coverage_pieces(self) -> Tuple[CoveragePiece, ...]:
        """All worked/stopped evidence pieces, one per local day/segment."""
        return tuple(
            piece
            for shift_line in self.shift_lines
            for piece in coverage_pieces(shift_line.coverage)
        )

    @property
    def copy_corrected_events(self) -> Tuple[EventLine, ...]:
        return tuple(
            line
            for line in self.event_lines
            if line.duplicate_confirmed and line.correction_note
        )

    def confirmed_for(self, shift_id: Optional[str] = None) -> int:
        rows = self.event_lines
        if shift_id is not None:
            rows = tuple(line for line in rows if line.shift.shift_id == shift_id)
        return sum(1 for line in rows if line.confirmed)

    def total_hours(self) -> float:
        return sum(line.hours for line in self.shift_lines)

    def total_confirmed(self) -> int:
        return sum(line.incident_count for line in self.shift_lines)

    def primary_submission(self, event_id: str) -> Optional[IncidentSubmission]:
        return primary_submissions(self.submissions).get(event_id)


@dataclass(frozen=True)
class SyncWindow:
    """An actual observation window shared by several local calendars."""

    window_id: str
    start: datetime
    end: datetime
    records: Tuple[DeviceRecord, ...]
    events: Tuple[PhysicalEvent, ...]

    def __post_init__(self):
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("Sync window bounds must be timezone aware")
        if self.end <= self.start:
            raise ValueError("Sync window end must follow start")

    @property
    def coverage(self) -> Coverage:
        projection = WorkShift(
            shift_id=self.window_id,
            zone="UTC",
            start=self.start,
            end=self.end,
        )
        return build_coverage(projection, self.records)


@dataclass(frozen=True)
class ZoneCoveragePiece:
    """An actual coverage interval clipped to a local calendar in a zone."""

    zone: str
    local_date: date
    window_id: str
    kind: str
    start: datetime
    end: datetime
    start_record: str
    end_record: Optional[str]

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600.0


@dataclass(frozen=True)
class ZoneSyncLine:
    """One actual window as seen on one local calendar date."""

    zone: str
    local_date: date
    window_id: str
    local_start: datetime
    local_end: datetime
    hours: float
    stop_hours: float
    event_ids: Tuple[str, ...]
    coverage_evidence: Tuple[str, ...]
    local_start_text: str = ""
    local_end_text: str = ""

    @property
    def event_count(self) -> int:
        return len(set(self.event_ids))


@dataclass(frozen=True)
class MergedSyncLine:
    """The same actual window after sharing two localized books."""

    window_id: str
    start: datetime
    end: datetime
    hours: float
    stop_hours: float
    event_ids: Tuple[str, ...]
    source_book_event_count: int
    coverage_evidence: Tuple[str, ...]

    @property
    def event_count(self) -> int:
        return len(set(self.event_ids))

    @property
    def duplicates_removed(self) -> int:
        return self.source_book_event_count - self.event_count


@dataclass(frozen=True)
class CoveragePiece:
    """A worked or stopped interval clipped to a local business date."""

    shift_id: str
    business_date: date
    zone: str
    kind: str
    start: datetime
    end: datetime
    start_record: str
    end_record: Optional[str]

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600.0


def coverage_pieces(coverage: Coverage) -> Tuple[CoveragePiece, ...]:
    """Split every coverage segment at each local midnight, preserving evidence."""
    pieces: List[CoveragePiece] = []
    worked_kind = "有效" if coverage.complete else "待核片段"
    for kind, segments in (
        (worked_kind, coverage.segments),
        ("停采", coverage.stopped),
    ):
        for segment in segments:
            for day in local_dates(segment.start, segment.end, coverage.shift.zone):
                day_start = _instant_on(day, time(0, 0), coverage.shift.zone)
                day_end = _instant_on(
                    day + timedelta(days=1), time(0, 0), coverage.shift.zone
                )
                piece_start = max(segment.start, day_start)
                piece_end = min(segment.end, day_end)
                if piece_end <= piece_start:
                    continue
                pieces.append(
                    CoveragePiece(
                        shift_id=coverage.shift.shift_id,
                        business_date=day,
                        zone=coverage.shift.zone,
                        kind=kind,
                        start=piece_start,
                        end=piece_end,
                        start_record=segment.start_record,
                        end_record=segment.end_record,
                    )
                )
    return tuple(sorted(pieces, key=lambda row: (row.start, row.shift_id, row.kind)))


def local_date(at: datetime, zone: str) -> date:
    """Convert an instant to the local calendar date in ``zone``."""
    return at.astimezone(ZoneInfo(zone)).date()


def local_dates(start: datetime, end: datetime, zone: str) -> List[date]:
    """List each local date touched by the half-open interval [start, end)."""
    zone_info = ZoneInfo(zone)
    current = start.astimezone(zone_info).date()
    last = (end - timedelta(microseconds=1)).astimezone(zone_info).date()
    dates = []
    while current <= last:
        dates.append(current)
        current += timedelta(days=1)
    return dates


def local_datetime_text(at: datetime, zone: str) -> str:
    """Format an instant in its local zone with a stable, audit-friendly form."""
    return at.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M:%S %z")


def utc_text(at: datetime) -> str:
    """Format an instant in UTC."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _instant_on(day: date, clock: time, zone: str) -> datetime:
    """Resolve a local wall clock to an instant, rejecting DST gaps."""
    zone_info = ZoneInfo(zone)
    candidate = datetime.combine(day, clock, tzinfo=zone_info)
    roundtrip = candidate.astimezone(timezone.utc).astimezone(zone_info)
    if roundtrip.replace(tzinfo=None) != candidate.replace(tzinfo=None):
        raise ValueError(f"{day} {clock} does not exist in {zone}")
    return candidate


def build_coverage(shift: WorkShift, records: Iterable[DeviceRecord]) -> Coverage:
    """Replay complete device records into worked and stopped intervals.

    The state at the shift start comes from the last record at or before the
    start.  Records after the shift end are ignored.  A stop is only valid if a
    recovery record closes it; an open stop at the end makes the evidence
    incomplete.  Duplicate same-state records are noise, not new shifts.
    """
    ordered = tuple(sorted(records, key=lambda record: (record.at, record.record_id)))
    in_window = tuple(record for record in ordered if record.at <= shift.end)

    warnings: List[str] = []
    prior = [record for record in in_window if record.at <= shift.start]
    if prior:
        state: Optional[DeviceState] = prior[-1].state
        cursor: Optional[datetime] = shift.start
        start_record: Optional[str] = (
            prior[-1].record_id if state == DeviceState.RUNNING else prior[-1].record_id
        )
    else:
        state = None
        cursor = None
        start_record = None

    segments: List[CoverageSegment] = []
    stopped: List[CoverageSegment] = []

    if state == DeviceState.STOPPED:
        warnings.append("shift-begins-during-stop")
        start_record = prior[-1].record_id if prior else None
    elif state == DeviceState.RUNNING and prior:
        # The last sign-in is the record that proves running coverage at start.
        start_record = prior[-1].record_id

    for record in in_window:
        if record.at <= shift.start:
            continue

        if state is None:
            state = record.state
            cursor = record.at
            start_record = record.record_id
            if state == DeviceState.STOPPED:
                warnings.append("records-begin-stopped")
            continue

        assert cursor is not None
        if record.state == state:
            warnings.append(f"duplicate-{record.state.value}-record")
            continue

        if state == DeviceState.RUNNING:
            segments.append(
                CoverageSegment(
                    start=max(cursor, shift.start),
                    end=record.at,
                    start_record=start_record or "",
                    end_record=record.record_id,
                    kind="worked",
                )
            )
            state = DeviceState.STOPPED
            cursor = record.at
            start_record = record.record_id
        else:
            stopped.append(
                CoverageSegment(
                    start=max(cursor, shift.start),
                    end=record.at,
                    start_record=start_record or "",
                    end_record=record.record_id,
                    kind="stopped",
                )
            )
            state = DeviceState.RUNNING
            cursor = record.at
            start_record = record.record_id

    if state == DeviceState.RUNNING and cursor is not None:
        if cursor < shift.end:
            segments.append(
                CoverageSegment(
                    start=max(cursor, shift.start),
                    end=shift.end,
                    start_record=start_record or "",
                    end_record=None,
                    kind="worked",
                )
            )
        if start_record is None and not prior:
            warnings.append("late-start")
    elif state == DeviceState.STOPPED and cursor is not None:
        if cursor >= shift.end:
            # A stop record at the shift hand-over closes the observation
            # cleanly; it is not an unrecovered mid-shift outage.
            pass
        else:
            stopped.append(
                CoverageSegment(
                    start=max(cursor, shift.start),
                    end=shift.end,
                    start_record=start_record or "",
                    end_record=None,
                    kind="stopped",
                )
            )
            warnings.append("missing-recovery-record")

    if not segments:
        warnings.append("no-observed-work")

    if prior and prior[-1].state == DeviceState.STOPPED:
        warnings.append("no-running-record-at-start")
    elif not prior and segments:
        # The first record was after the nominal start.  The opening minutes
        # are not observed, so coverage cannot be complete.
        first_start = min(segment.start for segment in segments)
        if first_start > shift.start:
            warnings.append("late-start")

    clean_segments = tuple(
        CoverageSegment(
            start=max(segment.start, shift.start),
            end=min(segment.end, shift.end),
            start_record=segment.start_record,
            end_record=segment.end_record,
            kind="worked",
        )
        for segment in segments
        if min(segment.end, shift.end) > max(segment.start, shift.start)
    )
    clean_stopped = tuple(
        CoverageSegment(
            start=max(segment.start, shift.start),
            end=min(segment.end, shift.end),
            start_record=segment.start_record,
            end_record=segment.end_record,
            kind="stopped",
        )
        for segment in stopped
        if min(segment.end, shift.end) > max(segment.start, shift.start)
    )

    invalidating = {
        "records-begin-stopped",
        "missing-recovery-record",
        "no-observed-work",
        "no-running-record-at-start",
        "late-start",
        "shift-begins-during-stop",
    }
    complete = bool(clean_segments) and not any(
        warning in invalidating for warning in warnings
    )

    return Coverage(
        shift=shift,
        records=in_window,
        segments=clean_segments,
        stopped=clean_stopped,
        warnings=tuple(sorted(set(warnings))),
        complete=complete,
    )


def primary_submissions(
    submissions: Sequence[IncidentSubmission],
) -> Dict[str, IncidentSubmission]:
    """Choose one canonical source copy per physical event.

    Preference is given to an original copy, then to the earliest submission.
    Duplicate copies stay in the evidence ledger but never add an event.
    """
    chosen: Dict[str, IncidentSubmission] = {}
    for submission in submissions:
        current = chosen.get(submission.event_id)
        if current is None:
            chosen[submission.event_id] = submission
            continue
        current_key = (
            0 if current.kind == "original" else 1,
            current.submitted_at,
            current.source_id,
        )
        new_key = (
            0 if submission.kind == "original" else 1,
            submission.submitted_at,
            submission.source_id,
        )
        if new_key < current_key:
            chosen[submission.event_id] = submission
    return chosen


def assign_events(
    shifts: Sequence[WorkShift],
    coverages: Dict[str, Coverage],
    events: Sequence[PhysicalEvent],
    submissions: Sequence[IncidentSubmission],
    applied_corrections: Sequence[Correction] = (),
) -> Tuple[EventLine, ...]:
    """Assign each physical event to the shift covering its true occurrence time."""
    primaries = primary_submissions(submissions)
    copies: Dict[str, int] = {}
    for submission in submissions:
        copies[submission.event_id] = copies.get(submission.event_id, 0) + 1
    source_ids_for_event: Dict[str, Set[str]] = {}
    for submission in submissions:
        source_ids_for_event.setdefault(submission.event_id, set()).add(
            submission.source_id
        )

    lines: List[EventLine] = []
    for event in sorted(events, key=lambda row: (row.occurred_at, row.event_id)):
        primary = primaries.get(event.event_id)
        source_id = primary.source_id if primary else ""
        source_count = copies.get(event.event_id, 0)
        matches = [
            shift for shift in shifts if shift.start <= event.occurred_at <= shift.end
        ]
        if not matches:
            lines.append(
                EventLine(
                    event=event,
                    shift=min(shifts, key=lambda row: abs(row.start - event.occurred_at)),
                    business_date=local_date(event.occurred_at, shifts[0].zone),
                    confirmed=False,
                    reason="无对应班次",
                    primary_source_id=source_id,
                    source_count=source_count,
                )
            )
            continue

        shift = min(matches, key=lambda row: (row.start, row.shift_id))
        coverage = coverages[shift.shift_id]
        if not event.observed:
            confirmed = False
            reason = "仅有口头说明，无观测佐证"
        elif coverage.complete and coverage.covers(event.occurred_at):
            confirmed = True
            reason = "设备覆盖内"
        elif coverage.stopped_at(event.occurred_at):
            confirmed = False
            reason = "设备停采，无有效观测"
        elif not coverage.complete:
            confirmed = False
            reason = "设备记录不完整"
        else:
            confirmed = False
            reason = "不在设备覆盖内"

        correction = next(
            (
                applied
                for applied in applied_corrections
                if applied.event_id == event.event_id
                and applied.decision == "确认重复报送"
                and applied.source_id in source_ids_for_event.get(event.event_id, set())
                and applied.source_id != source_id
            ),
            None,
        )
        correction_note = ""
        if correction is not None:
            correction_note = (
                f"{correction.correction_id}: {correction.decision}"
                f"（{correction.source_id}，{correction.reported_at:%Y-%m-%d %H:%M}）"
            )

        lines.append(
            EventLine(
                event=event,
                shift=shift,
                business_date=local_date(event.occurred_at, shift.zone),
                confirmed=confirmed,
                reason=reason,
                primary_source_id=source_id,
                source_count=source_count,
                duplicate_confirmed=correction is not None,
                correction_note=correction_note,
            )
        )
    return tuple(lines)


def _split_interval(
    start: datetime, end: datetime, zone: str, kind: str
) -> List[CoverageSegment]:
    """Split one actual interval into local-midnight-bounded pieces."""
    pieces: List[CoverageSegment] = []
    for day in local_dates(start, end, zone):
        day_start = _instant_on(day, time(0, 0), zone)
        day_end = _instant_on(day + timedelta(days=1), time(0, 0), zone)
        piece_start = max(start, day_start)
        piece_end = min(end, day_end)
        if piece_end > piece_start:
            pieces.append(
                CoverageSegment(
                    start=piece_start,
                    end=piece_end,
                    start_record="",
                    end_record=None,
                    kind=kind,
                )
            )
    return pieces


def _assemble_day_line(
    business_date: date,
    zone: str,
    shift_ids: Sequence[str],
    worked: Sequence[CoverageSegment],
    stopped: Sequence[CoverageSegment],
    events: Sequence[EventLine],
) -> DayLine:
    hours = sum(segment.hours for segment in worked)
    stop_hours = sum(segment.hours for segment in stopped)
    event_ids = tuple(
        line.event.event_id
        for line in events
        if line.confirmed and line.business_date == business_date
    )
    coverage_ids = tuple(
        sorted(
            {
                record_id
                for segment in tuple(worked) + tuple(stopped)
                for record_id in (segment.start_record, segment.end_record)
                if record_id
            }
        )
    )
    notes = []
    for segment in sorted(tuple(worked) + tuple(stopped), key=lambda row: row.start):
        local_start = segment.start.astimezone(ZoneInfo(zone)).strftime("%H:%M")
        local_end = segment.end.astimezone(ZoneInfo(zone)).strftime("%H:%M")
        label = "有效" if segment.kind == "worked" else "停采"
        notes.append(f"{label} {local_start}–{local_end}")
    return DayLine(
        business_date=business_date,
        zone=zone,
        hours=hours,
        stop_hours=stop_hours,
        incident_count=len(set(event_ids)),
        shift_ids=tuple(shift_ids),
        segment_text="; ".join(notes),
        coverage_evidence=coverage_ids,
        event_evidence=tuple(sorted(set(event_ids))),
    )


def build_shift_lines(
    shifts: Sequence[WorkShift],
    coverages: Dict[str, Coverage],
    event_lines: Sequence[EventLine],
) -> Tuple[ShiftLine, ...]:
    """Build one shift row plus one drill-down slice per local date."""
    result: List[ShiftLine] = []
    for shift in sorted(shifts, key=lambda row: (row.start, row.shift_id)):
        coverage = coverages[shift.shift_id]
        events = [
            line for line in event_lines if line.shift.shift_id == shift.shift_id
        ]
        slices: List[DayLine] = []
        for day in local_dates(shift.start, shift.end, shift.zone):
            day_start = _instant_on(day, time(0, 0), shift.zone)
            day_end = _instant_on(day + timedelta(days=1), time(0, 0), shift.zone)
            worked_pieces = []
            stopped_pieces = []
            for segment in (coverage.segments if coverage.complete else ()):
                if min(segment.end, day_end) <= max(segment.start, day_start):
                    continue
                worked_pieces.append(
                    CoverageSegment(
                        start=max(segment.start, day_start),
                        end=min(segment.end, day_end),
                        start_record=segment.start_record,
                        end_record=segment.end_record,
                        kind="worked",
                    )
                )
            for segment in coverage.stopped:
                if min(segment.end, day_end) <= max(segment.start, day_start):
                    continue
                stopped_pieces.append(
                    CoverageSegment(
                        start=max(segment.start, day_start),
                        end=min(segment.end, day_end),
                        start_record=segment.start_record,
                        end_record=segment.end_record,
                        kind="stopped",
                    )
                )
            slices.append(
                _assemble_day_line(
                    day,
                    shift.zone,
                    (shift.shift_id,),
                    worked_pieces,
                    stopped_pieces,
                    events,
                )
            )

        result.append(
            ShiftLine(
                shift=shift,
                hours=coverage.effective_hours,
                stop_hours=coverage.stop_hours,
                incident_count=sum(1 for line in events if line.confirmed),
                slices=tuple(slices),
                coverage=coverage,
                coverage_status=coverage.status,
            )
        )
    return tuple(result)


def recommended_periods(shifts: Sequence[WorkShift]) -> Tuple[ReportPeriod, ...]:
    """Derive one report calendar per zone from the shifts themselves."""
    periods: List[ReportPeriod] = []
    for zone in sorted({shift.zone for shift in shifts}):
        dates: Set[date] = set()
        for shift in shifts:
            if shift.zone == zone:
                dates.update(local_dates(shift.start, shift.end, zone))
        periods.append(ReportPeriod(zone=zone, dates=tuple(sorted(dates))))
    return tuple(periods)


def build_day_lines(
    shift_lines: Sequence[ShiftLine], periods: Sequence[ReportPeriod]
) -> Tuple[DayLine, ...]:
    """Aggregate per-shift local day slices into daily report rows."""
    rows: List[DayLine] = []
    for period in periods:
        for day in period.dates:
            matching = [
                slice_line
                for shift_line in shift_lines
                if shift_line.shift.zone == period.zone
                for slice_line in shift_line.slices
                if slice_line.business_date == day
            ]
            if not matching:
                rows.append(
                    DayLine(
                        business_date=day,
                        zone=period.zone,
                        hours=0.0,
                        stop_hours=0.0,
                        incident_count=0,
                        shift_ids=(),
                        segment_text="无有效观测",
                        coverage_evidence=(),
                        event_evidence=(),
                    )
                )
                continue
            event_ids: Set[str] = set()
            for item in matching:
                event_ids.update(item.event_evidence)
            rows.append(
                DayLine(
                    business_date=day,
                    zone=period.zone,
                    hours=sum(item.hours for item in matching),
                    stop_hours=sum(item.stop_hours for item in matching),
                    incident_count=len(event_ids),
                    shift_ids=tuple(
                        sorted({shift_id for item in matching for shift_id in item.shift_ids})
                    ),
                    segment_text="; ".join(
                        item.segment_text for item in matching if item.segment_text
                    ),
                    coverage_evidence=tuple(
                        sorted(
                            {
                                evidence
                                for item in matching
                                for evidence in item.coverage_evidence
                            }
                        )
                    ),
                    event_evidence=tuple(sorted(event_ids)),
                )
            )
    return tuple(rows)


def hourly_rate(count: int, hours: float) -> Optional[float]:
    """Incidents per exposed hour; None means no valid observation."""
    if hours <= 0:
        return None
    return count / hours


def validate_report(
    shifts: Sequence[WorkShift],
    coverages: Dict[str, Coverage],
    events: Sequence[PhysicalEvent],
    submissions: Sequence[IncidentSubmission],
    applied_corrections: Sequence[Correction],
) -> Tuple[str, ...]:
    """Return audit warnings for duplicate copies and uncovered events."""
    warnings: List[str] = []

    for shift in shifts:
        coverage = coverages[shift.shift_id]
        for warning in coverage.warnings:
            warnings.append(f"shift {shift.shift_id}: {warning}")

    copies: Dict[str, List[IncidentSubmission]] = {}
    for submission in submissions:
        copies.setdefault(submission.event_id, []).append(submission)
    for event_id, rows in copies.items():
        if len(rows) > 1:
            kinds = ", ".join(row.source_id for row in rows)
            warnings.append(f"event {event_id}: {len(rows)} source copies ({kinds})")

    for event in events:
        match = next(
            (shift for shift in shifts if shift.start <= event.occurred_at <= shift.end),
            None,
        )
        if match is None:
            warnings.append(f"event {event.event_id}: outside every shift")
            continue
        coverage = coverages[match.shift_id]
        if not coverage.covers(event.occurred_at) and coverage.complete:
            warnings.append(
                f"event {event.event_id}: {event.occurred_at.isoformat()} is not in "
                "the device-covered interval"
            )
        elif coverage.stopped_at(event.occurred_at):
            warnings.append(
                f"event {event.event_id}: {event.occurred_at.isoformat()} is in a "
                "device stop and is pending"
            )

    applied = {correction.correction_id for correction in applied_corrections}
    for correction in applied_corrections:
        event_ids = {event.event_id for event in events}
        source_ids = {submission.source_id for submission in submissions}
        if correction.event_id not in event_ids or correction.source_id not in source_ids:
            warnings.append(
                f"correction {correction.correction_id}: target is not present"
            )
    if len(applied) != len(applied_corrections):
        warnings.append("duplicate correction ids")

    return tuple(warnings)


def build_report(
    *,
    version: str,
    shifts: Sequence[WorkShift],
    device_records: Sequence[DeviceRecord],
    events: Sequence[PhysicalEvent],
    submissions: Sequence[IncidentSubmission],
    corrections: Sequence[Correction] = (),
    applied_corrections: Sequence[Correction] = (),
    periods: Optional[Sequence[ReportPeriod]] = None,
) -> Report:
    """Derive every report number from the same evidence snapshot."""
    coverages = {
        shift.shift_id: build_coverage(shift, device_records) for shift in shifts
    }
    event_lines = assign_events(
        shifts, coverages, events, submissions, applied_corrections
    )
    shift_lines = build_shift_lines(shifts, coverages, event_lines)
    report_periods = tuple(periods) if periods is not None else recommended_periods(shifts)
    day_lines = build_day_lines(shift_lines, report_periods)
    warnings = validate_report(
        shifts, coverages, events, submissions, applied_corrections
    )

    return Report(
        version=version,
        applied_corrections=tuple(applied_corrections),
        shifts=tuple(shifts),
        events=tuple(events),
        submissions=tuple(submissions),
        coverages=coverages,
        event_lines=event_lines,
        shift_lines=shift_lines,
        day_lines=day_lines,
        periods=report_periods,
        warnings=warnings,
    )


def build_sync_evidence(
    sync: SyncWindow, zones: Sequence[str]
) -> Tuple[ZoneCoveragePiece, ...]:
    """Split the one actual window once per requested local calendar.

    These pieces are the single source for both the localized pages and the
    merged page.  Sharing a localized page never creates a second actual
    interval; it only adds a projection of the same pieces.
    """
    coverage = sync.coverage
    if not coverage.complete:
        raise ValueError("Sync window needs complete device coverage evidence")

    pieces: List[ZoneCoveragePiece] = []
    for zone in zones:
        for kind, segments in (
            ("有效", coverage.segments),
            ("停采", coverage.stopped),
        ):
            for segment in segments:
                for piece in _split_interval(segment.start, segment.end, zone, kind):
                    pieces.append(
                        ZoneCoveragePiece(
                            zone=zone,
                            local_date=local_date(piece.start, zone),
                            window_id=sync.window_id,
                            kind=kind,
                            start=piece.start,
                            end=piece.end,
                            start_record=segment.start_record,
                            end_record=segment.end_record,
                        )
                    )
    return tuple(sorted(pieces, key=lambda row: (row.zone, row.start, row.kind)))


def build_zone_sync(
    sync: SyncWindow, zones: Sequence[str]
) -> Tuple[Tuple[ZoneSyncLine, ...], MergedSyncLine]:
    """Report the same actual window in several local calendars, then merge.

    The per-zone rows may share the same physical events.  The merged row uses
    a set of event ids and the once-only actual coverage hours, so sharing two
    localized books cannot add the event twice to the merged page.
    """
    coverage = sync.coverage
    if not coverage.complete:
        raise ValueError("Sync window needs complete device coverage evidence")

    evidence_pieces = build_sync_evidence(sync, zones)
    zone_rows: List[ZoneSyncLine] = []
    for zone in zones:
        for day in local_dates(sync.start, sync.end, zone):
            day_start = _instant_on(day, time(0, 0), zone)
            day_end = _instant_on(day + timedelta(days=1), time(0, 0), zone)
            local_start = max(sync.start, day_start)
            local_end = min(sync.end, day_end)
            worked = [
                piece
                for piece in evidence_pieces
                if piece.zone == zone
                and piece.local_date == day
                and piece.kind == "有效"
            ]
            stopped = [
                piece
                for piece in evidence_pieces
                if piece.zone == zone
                and piece.local_date == day
                and piece.kind == "停采"
            ]
            inside = [
                event
                for event in sync.events
                if local_start <= event.occurred_at < local_end
                and event.observed
                and coverage.covers(event.occurred_at)
            ]
            evidence = tuple(
                sorted(
                    {
                        record_id
                        for piece in worked + stopped
                        for record_id in (piece.start_record, piece.end_record)
                        if record_id
                    }
                )
            )
            zone_rows.append(
                ZoneSyncLine(
                    zone=zone,
                    local_date=day,
                    window_id=sync.window_id,
                    local_start=local_start,
                    local_end=local_end,
                    hours=sum(piece.hours for piece in worked),
                    stop_hours=sum(piece.hours for piece in stopped),
                    event_ids=tuple(sorted(event.event_id for event in inside)),
                    coverage_evidence=evidence,
                    local_start_text=local_datetime_text(local_start, zone),
                    local_end_text=local_datetime_text(local_end, zone),
                )
            )

    book_event_count = sum(row.event_count for row in zone_rows)
    merged_ids = tuple(
        sorted(
            {
                event_id
                for row in zone_rows
                for event_id in row.event_ids
            }
        )
    )
    evidence = tuple(
        sorted(
            {
                record_id
                for segment in coverage.segments + coverage.stopped
                for record_id in (segment.start_record, segment.end_record)
                if record_id
            }
        )
    )
    merged = MergedSyncLine(
        window_id=sync.window_id,
        start=sync.start,
        end=sync.end,
        hours=coverage.hours,
        stop_hours=coverage.stop_hours,
        event_ids=merged_ids,
        source_book_event_count=book_event_count,
        coverage_evidence=evidence,
    )
    return tuple(zone_rows), merged
