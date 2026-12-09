"""Reconcile sharded queue-wait events into daily and monthly reports.

The module turns raw events coming from independent collection shards into
deterministic wait records.  It implements the reporting rules used by the
queue daily report:

* A wait that crosses a day boundary is kept as one segment and its minutes
  are split at midnight, so a ``23:58`` to ``00:06`` wait contributes two
  minutes to the first day and six to the next.
* The missing collection minutes around midnight are only bridged into a
  single eight-minute record when a real duration credential covers the
  gap.  Otherwise the uncovered range is reported as an unprovable
  interval.
* A legal reopen after a genuine completion starts a new handling segment
  (``(request_id, segment_no)`` identity) and is counted independently.
  A reopen without a preceding completion does not create a new count.
* Confirmed downtime is excluded from valid minutes and breaks the longest
  corroborated continuous wait.  Merely uncollected minutes are reported as
  unprovable intervals instead of being invented as waiting time.
* Display labels may be reused on different days; identity always comes
  from the stable request number and handling segment number.
* Aggregation is independent of shard sizes and arrival/completion order.
* :class:`QueueReportStore` only recomputes the request that received new
  evidence; already issued monthly reports stay frozen and are not
  rescanned.

The computation is minute granularity, which matches the minute-level
collection windows in the raw volume.  Timestamps may be ``datetime``
objects, ISO strings or epoch seconds; naive timestamps are interpreted in
the report wall-clock timezone (default UTC).

Examples
--------

>>> from datetime import datetime
>>> from joblib.queue_report import build_queue_report
>>> events = [
...     {"request_id": "REQ-1", "segment_no": 1, "type": "start",
...      "timestamp": datetime(2026, 3, 10, 23, 58)},
...     {"request_id": "REQ-1", "segment_no": 1, "type": "complete",
...      "timestamp": datetime(2026, 3, 11, 0, 6)},
...     {"request_id": "REQ-1", "segment_no": 1, "type": "duration_evidence",
...      "start": datetime(2026, 3, 10, 23, 58),
...      "end": datetime(2026, 3, 11, 0, 6)},
... ]
>>> report = build_queue_report(events)
>>> report.daily_valid_minutes
{datetime.date(2026, 3, 10): 2, datetime.date(2026, 3, 11): 6}
>>> report.longest_corroborated_wait.minutes
8
>>> report.unprovable_intervals
[]
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

__all__ = [
    "DOWNTIME",
    "GAP",
    "START",
    "COMPLETE",
    "REOPEN",
    "COVERAGE",
    "EVIDENCE",
    "RawQueueEvent",
    "CorroboratedRun",
    "CorroboratedWait",
    "UnprovableInterval",
    "DowntimeRun",
    "ResolvedSegment",
    "DayRequestDetail",
    "DayReport",
    "MonthReport",
    "QueueReport",
    "QueueReportBuilder",
    "QueueReportStore",
    "build_queue_report",
    "parse_event",
]

EPOCH_NAIVE = datetime(1970, 1, 1)

START = "start"
COMPLETE = "complete"
REOPEN = "reopen"
DOWNTIME = "downtime"
COVERAGE = "coverage"
GAP = "gap"
EVIDENCE = "evidence"

BUCKET_GAP = "gap"
BUCKET_EVIDENCE = "evidence"
BUCKET_DOWNTIME = "downtime"

_KIND_ALIASES: dict[str, str] = {
    "start": START,
    "started": START,
    "starts": START,
    "submit": START,
    "submitted": START,
    "submission": START,
    "enqueue": START,
    "enqueued": START,
    "queue": START,
    "queued": START,
    "wait_start": START,
    "opened": START,
    "open": START,
    "create": START,
    "created": START,
    "request": START,
    "complete": COMPLETE,
    "completed": COMPLETE,
    "completion": COMPLETE,
    "finish": COMPLETE,
    "finished": COMPLETE,
    "done": COMPLETE,
    "success": COMPLETE,
    "succeeded": COMPLETE,
    "successful": COMPLETE,
    "closed": COMPLETE,
    "close": COMPLETE,
    "real_completion": COMPLETE,
    "genuine_completion": COMPLETE,
    "完结": COMPLETE,
    "真实完结": COMPLETE,
    "完成": COMPLETE,
    "reopen": REOPEN,
    "reopened": REOPEN,
    "re-open": REOPEN,
    "re_opened": REOPEN,
    "reopen_segment": REOPEN,
    "restart": REOPEN,
    "重开": REOPEN,
    "重新打开": REOPEN,
    "downtime": DOWNTIME,
    "outage": DOWNTIME,
    "shutdown": DOWNTIME,
    "down": DOWNTIME,
    "downtime_start": DOWNTIME,
    "outage_start": DOWNTIME,
    "shutdown_start": DOWNTIME,
    "downtime_end": DOWNTIME,
    "outage_end": DOWNTIME,
    "shutdown_end": DOWNTIME,
    "停机": DOWNTIME,
    "停机开始": DOWNTIME,
    "停机结束": DOWNTIME,
    "coverage": COVERAGE,
    "collection": COVERAGE,
    "collected": COVERAGE,
    "collection_window": COVERAGE,
    "collect_window": COVERAGE,
    "window": COVERAGE,
    "observation": COVERAGE,
    "observations": COVERAGE,
    "sample": COVERAGE,
    "samples": COVERAGE,
    "heartbeat": COVERAGE,
    "heartbeats": COVERAGE,
    "data": COVERAGE,
    "measurement": COVERAGE,
    "采集": COVERAGE,
    "采集窗口": COVERAGE,
    "观测": COVERAGE,
    "gap": GAP,
    "missing": GAP,
    "missing_data": GAP,
    "missing_window": GAP,
    "no_data": GAP,
    "nodata": GAP,
    "uncollected": GAP,
    "uncollected_minutes": GAP,
    "collection_gap": GAP,
    "absence": GAP,
    "absent": GAP,
    "hole": GAP,
    "缺口": GAP,
    "未采集": GAP,
    "没采到数据": GAP,
    "evidence": EVIDENCE,
    "credential": EVIDENCE,
    "credentials": EVIDENCE,
    "duration_evidence": EVIDENCE,
    "duration_proof": EVIDENCE,
    "continuity": EVIDENCE,
    "continuous": EVIDENCE,
    "continuity_evidence": EVIDENCE,
    "proof": EVIDENCE,
    "corroboration": EVIDENCE,
    "corroborated": EVIDENCE,
    "persistence": EVIDENCE,
    "持续凭据": EVIDENCE,
    "真实持续凭据": EVIDENCE,
    "持续证据": EVIDENCE,
    "凭据": EVIDENCE,
}

_REQUEST_KEYS = (
    "request_id",
    "request_no",
    "request_number",
    "stable_request_id",
    "req_id",
    "request",
    "requestid",
    "请求号",
    "稳定请求号",
)
_SEGMENT_KEYS = (
    "segment_no",
    "segment_id",
    "segment_number",
    "segment",
    "handling_segment_no",
    "handling_segment",
    "segmentno",
    "办理段号",
    "段号",
)
_DISPLAY_KEYS = (
    "display_id",
    "display_no",
    "display_label",
    "display_number",
    "label",
    "display",
    "显示号",
)
_SHARD_KEYS = ("shard", "shard_id", "source_shard", "shard_name", "片")
_EVENT_ID_KEYS = ("event_id", "id", "event_no", "事件号")
_TIME_KEYS = (
    "timestamp",
    "time",
    "at",
    "ts",
    "event_time",
    "occurred_at",
    "occur_time",
    "事件时间",
    "时间",
)
_START_KEYS = ("start", "start_time", "began_at", "begin", "from", "开始时间", "开始")
_END_KEYS = ("end", "end_time", "finished_at", "finish", "to", "结束时间", "结束")
_WINDOW_KEYS = (
    "window",
    "interval",
    "range",
    "collection_window",
    "collect_window",
    "time_window",
    "duration_window",
    "窗口",
    "采集窗口",
)
_TYPE_KEYS = ("type", "kind", "event_type", "event", "category", "类型")


def _first_present(mapping: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _parse_datetime(value: Any, timezone_: timezone | None = None) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1e11:
            number /= 1000.0
        parsed = datetime.fromtimestamp(number, tz=timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"Could not parse timestamp: {value!r}") from exc
    else:
        raise TypeError(f"Unsupported timestamp value: {value!r}")

    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone_ or timezone.utc).replace(tzinfo=None)
    return parsed


def _parse_window(
    value: Any, timezone_: timezone | None
) -> tuple[datetime, datetime] | None:
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return _parse_datetime(value[0], timezone_), _parse_datetime(
            value[1], timezone_
        )
    if isinstance(value, dict):
        start = _first_present(value, _START_KEYS + ("start_at",))
        end = _first_present(value, _END_KEYS + ("end_at",))
        if start is not None and end is not None:
            return _parse_datetime(start, timezone_), _parse_datetime(end, timezone_)
    return None


def minute_index(value: datetime) -> int:
    return int((value - EPOCH_NAIVE).total_seconds() // 60)


def minute_datetime(index: int) -> datetime:
    return EPOCH_NAIVE + timedelta(minutes=index)


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


@dataclass(frozen=True)
class RawQueueEvent:
    """One normalized raw event from a collection shard."""

    request_id: str
    kind: str
    timestamp: datetime | None = None
    start: datetime | None = None
    end: datetime | None = None
    segment_no: str | int | None = None
    display_id: str | None = None
    shard: str | None = None
    event_id: str | None = None
    downtime_phase: str | None = None
    signature: str = ""

    @property
    def sort_time(self) -> datetime:
        if self.timestamp is not None:
            return self.timestamp
        if self.start is not None:
            return self.start
        if self.end is not None:
            return self.end
        return EPOCH_NAIVE

    def interval(self) -> tuple[datetime, datetime] | None:
        if self.start is not None and self.end is not None:
            return self.start, self.end
        return None


def parse_event(
    event: Any, *, shard: str | None = None, timezone_: timezone | None = None
) -> RawQueueEvent:
    """Normalize a dict (or :class:`RawQueueEvent`) into a :class:`RawQueueEvent`.

    The parser accepts the English and Chinese field aliases used by the raw
    volume so shards produced by different collection jobs can be ingested
    directly.
    """
    if isinstance(event, RawQueueEvent):
        if shard is not None and event.shard is None:
            return RawQueueEvent(
                request_id=event.request_id,
                kind=event.kind,
                timestamp=event.timestamp,
                start=event.start,
                end=event.end,
                segment_no=event.segment_no,
                display_id=event.display_id,
                shard=shard,
                event_id=event.event_id,
                downtime_phase=event.downtime_phase,
                signature=event.signature,
            )
        return event

    if not isinstance(event, dict):
        raise TypeError("Queue events must be mappings or RawQueueEvent instances")

    request_id = _first_present(event, _REQUEST_KEYS)
    if request_id is None:
        raise ValueError(f"Queue event is missing a stable request id: {event!r}")
    request_id = str(request_id)

    segment_no = _first_present(event, _SEGMENT_KEYS)
    display_id = _first_present(event, _DISPLAY_KEYS)
    if display_id is not None:
        display_id = str(display_id)
    source_shard = _first_present(event, _SHARD_KEYS)
    if source_shard is not None:
        source_shard = str(source_shard)
    if shard is not None:
        source_shard = shard
    event_id = _first_present(event, _EVENT_ID_KEYS)
    if event_id is not None:
        event_id = str(event_id)

    raw_kind = _first_present(event, _TYPE_KEYS)
    kind_text = str(raw_kind).strip().lower() if raw_kind is not None else ""
    kind = _KIND_ALIASES.get(kind_text)
    downtime_phase = None
    if kind == DOWNTIME and kind_text in (
        "downtime_start",
        "outage_start",
        "shutdown_start",
        "停机开始",
    ):
        downtime_phase = "start"
    elif kind == DOWNTIME and kind_text in (
        "downtime_end",
        "outage_end",
        "shutdown_end",
        "停机结束",
    ):
        downtime_phase = "end"
    if kind is None:
        window = _parse_window(_first_present(event, _WINDOW_KEYS), timezone_)
        if window is not None:
            kind = COVERAGE
        else:
            kind = START

    timezone_ = timezone_ or timezone.utc
    point = _first_present(event, _TIME_KEYS)
    timestamp = _parse_datetime(point, timezone_) if point is not None else None

    start_value = _first_present(event, _START_KEYS)
    end_value = _first_present(event, _END_KEYS)
    start = _parse_datetime(start_value, timezone_) if start_value is not None else None
    end = _parse_datetime(end_value, timezone_) if end_value is not None else None

    window = _parse_window(_first_present(event, _WINDOW_KEYS), timezone_)
    if window is not None:
        window_start, window_end = window
        start = window_start if start is None else min(start, window_start)
        end = window_end if end is None else max(end, window_end)

    if timestamp is None and start is not None:
        timestamp = start

    signature = "|".join(
        (
            request_id,
            str(segment_no),
            str(display_id),
            kind,
            downtime_phase or "",
            timestamp.isoformat() if timestamp else "",
            start.isoformat() if start else "",
            end.isoformat() if end else "",
        )
    )

    return RawQueueEvent(
        request_id=request_id,
        kind=kind,
        timestamp=timestamp,
        start=start,
        end=end,
        segment_no=segment_no,
        display_id=display_id,
        shard=source_shard,
        event_id=event_id,
        downtime_phase=downtime_phase,
        signature=signature,
    )


@dataclass(frozen=True)
class CorroboratedRun:
    """A maximal continuous span fully supported by evidence."""

    start: datetime
    end: datetime
    minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "minutes": self.minutes,
        }


@dataclass(frozen=True)
class CorroboratedWait(CorroboratedRun):
    """A corroborated run together with its stable request identity."""

    request_id: str = ""
    segment_no: str | int | None = None

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data.update({"request_id": self.request_id, "segment_no": self.segment_no})
        return data


@dataclass(frozen=True)
class UnprovableInterval:
    """A span inside a wait for which no duration evidence was collected."""

    request_id: str
    segment_no: str | int | None
    start: datetime
    end: datetime
    minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "segment_no": self.segment_no,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "minutes": self.minutes,
        }


@dataclass(frozen=True)
class DowntimeRun:
    """A confirmed real downtime span."""

    start: datetime
    end: datetime
    minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "minutes": self.minutes,
        }


@dataclass(frozen=True)
class ResolvedSegment:
    """One independent handling segment of one stable request."""

    request_id: str
    segment_no: str | int
    start: datetime
    end: datetime
    nominal_minutes: int
    valid_minutes: int
    downtime_minutes: int
    unproven_minutes: int
    corroborated_runs: tuple[CorroboratedRun, ...] = field(default_factory=tuple)
    downtime_runs: tuple[DowntimeRun, ...] = field(default_factory=tuple)
    unprovable_intervals: tuple[UnprovableInterval, ...] = field(default_factory=tuple)

    @property
    def longest_corroborated_minutes(self) -> int:
        return max((run.minutes for run in self.corroborated_runs), default=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "segment_no": self.segment_no,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "nominal_minutes": self.nominal_minutes,
            "valid_minutes": self.valid_minutes,
            "downtime_minutes": self.downtime_minutes,
            "unproven_minutes": self.unproven_minutes,
            "longest_corroborated_minutes": self.longest_corroborated_minutes,
            "corroborated_runs": [run.to_dict() for run in self.corroborated_runs],
            "downtime_runs": [run.to_dict() for run in self.downtime_runs],
            "unprovable_intervals": [
                item.to_dict() for item in self.unprovable_intervals
            ],
        }


@dataclass(frozen=True)
class DayRequestDetail:
    """Per-request attribution for one calendar day (the two-day detail)."""

    day: date
    request_id: str
    segment_no: str | int
    valid_minutes: int
    downtime_minutes: int
    unproven_minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "request_id": self.request_id,
            "segment_no": self.segment_no,
            "valid_minutes": self.valid_minutes,
            "downtime_minutes": self.downtime_minutes,
            "unproven_minutes": self.unproven_minutes,
        }


@dataclass
class DayReport:
    day: date
    valid_minutes: int = 0
    downtime_minutes: int = 0
    unproven_minutes: int = 0
    wait_count: int = 0
    details: list[DayRequestDetail] = field(default_factory=list)
    status: str = "draft"

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "valid_minutes": self.valid_minutes,
            "downtime_minutes": self.downtime_minutes,
            "unproven_minutes": self.unproven_minutes,
            "independent_wait_count": self.wait_count,
            "status": self.status,
            "details": [detail.to_dict() for detail in self.details],
        }


@dataclass
class MonthReport:
    month: str
    independent_wait_count: int = 0
    valid_minutes: int = 0
    downtime_minutes: int = 0
    unproven_minutes: int = 0
    longest_corroborated_minutes: int = 0
    days: list[DayReport] = field(default_factory=list)
    unprovable_intervals: list[UnprovableInterval] = field(default_factory=list)
    status: str = "draft"
    revision: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "month": self.month,
            "status": self.status,
            "revision": self.revision,
            "independent_wait_count": self.independent_wait_count,
            "valid_minutes": self.valid_minutes,
            "downtime_minutes": self.downtime_minutes,
            "unproven_minutes": self.unproven_minutes,
            "longest_corroborated_minutes": self.longest_corroborated_minutes,
            "days": [day.to_dict() for day in self.days],
            "unprovable_intervals": [
                item.to_dict() for item in self.unprovable_intervals
            ],
        }


@dataclass
class QueueReport:
    """The reconciled report: daily minutes, monthly counts, longest wait, gaps."""

    daily_valid_minutes: dict[date, int] = field(default_factory=dict)
    daily_downtime_minutes: dict[date, int] = field(default_factory=dict)
    daily_unproven_minutes: dict[date, int] = field(default_factory=dict)
    monthly_independent_wait_counts: dict[str, int] = field(default_factory=dict)
    monthly_valid_minutes: dict[str, int] = field(default_factory=dict)
    monthly_downtime_minutes: dict[str, int] = field(default_factory=dict)
    monthly_unproven_minutes: dict[str, int] = field(default_factory=dict)
    monthly_longest_corroborated: dict[str, int] = field(default_factory=dict)
    segments: list[ResolvedSegment] = field(default_factory=list)
    longest_corroborated_wait: CorroboratedWait | None = None
    unprovable_intervals: list[UnprovableInterval] = field(default_factory=list)
    day_details: list[DayRequestDetail] = field(default_factory=list)
    day_reports: dict[date, DayReport] = field(default_factory=dict)
    month_reports: dict[str, MonthReport] = field(default_factory=dict)

    @property
    def valid_minutes_by_day(self) -> dict[date, int]:
        return self.daily_valid_minutes

    @property
    def daily_minutes(self) -> dict[date, int]:
        return self.daily_valid_minutes

    @property
    def independent_wait_count_by_month(self) -> dict[str, int]:
        return self.monthly_independent_wait_counts

    @property
    def longest_wait(self) -> CorroboratedWait | None:
        return self.longest_corroborated_wait

    @property
    def unverified_intervals(self) -> list[UnprovableInterval]:
        return self.unprovable_intervals

    def daily_report(self, day: date | str) -> DayReport:
        if isinstance(day, str):
            day = date.fromisoformat(day)
        return self.day_reports[day]

    def monthly_report(self, month: str) -> MonthReport:
        return self.month_reports[month]

    def headline(self) -> dict[str, Any]:
        """Return the four simultaneously queryable headline answers."""
        return {
            "daily_valid_minutes": {
                day.isoformat(): minutes
                for day, minutes in sorted(self.daily_valid_minutes.items())
            },
            "monthly_independent_wait_count": dict(
                sorted(self.monthly_independent_wait_counts.items())
            ),
            "longest_corroborated_wait": (
                self.longest_corroborated_wait.to_dict()
                if self.longest_corroborated_wait is not None
                else None
            ),
            "unprovable_intervals": [
                item.to_dict() for item in self.unprovable_intervals
            ],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "daily_valid_minutes": {
                day.isoformat(): minutes
                for day, minutes in sorted(self.daily_valid_minutes.items())
            },
            "daily_downtime_minutes": {
                day.isoformat(): minutes
                for day, minutes in sorted(self.daily_downtime_minutes.items())
            },
            "daily_unproven_minutes": {
                day.isoformat(): minutes
                for day, minutes in sorted(self.daily_unproven_minutes.items())
            },
            "monthly_independent_wait_counts": dict(
                sorted(self.monthly_independent_wait_counts.items())
            ),
            "monthly_valid_minutes": dict(sorted(self.monthly_valid_minutes.items())),
            "monthly_downtime_minutes": dict(
                sorted(self.monthly_downtime_minutes.items())
            ),
            "monthly_unproven_minutes": dict(
                sorted(self.monthly_unproven_minutes.items())
            ),
            "monthly_longest_corroborated": dict(
                sorted(self.monthly_longest_corroborated.items())
            ),
            "longest_corroborated_wait": (
                self.longest_corroborated_wait.to_dict()
                if self.longest_corroborated_wait is not None
                else None
            ),
            "unprovable_intervals": [
                item.to_dict() for item in self.unprovable_intervals
            ],
            "day_details": [detail.to_dict() for detail in self.day_details],
            "segments": [segment.to_dict() for segment in self.segments],
            "day_reports": {
                day.isoformat(): report.to_dict()
                for day, report in sorted(self.day_reports.items())
            },
            "month_reports": {
                month: report.to_dict()
                for month, report in sorted(self.month_reports.items())
            },
        }

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(
            self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=False
        )


_KIND_ORDER = {
    START: 0,
    REOPEN: 1,
    COMPLETE: 2,
    COVERAGE: 3,
    EVIDENCE: 3,
    GAP: 4,
    DOWNTIME: 5,
}


def _event_sort_key(event: RawQueueEvent) -> tuple[float, int, str]:
    return (
        event.sort_time.timestamp(),
        _KIND_ORDER.get(event.kind, 9),
        event.signature,
    )


def _mark_range(
    states: dict[int, str], start: datetime, end: datetime, state: str
) -> None:
    first = minute_index(start)
    last = minute_index(end)
    for index in range(first, last):
        states[index] = state


def _runs_from_buckets(states: dict[int, str], wanted: str) -> list[tuple[int, int]]:
    indices = sorted(index for index, state in states.items() if state == wanted)
    runs: list[tuple[int, int]] = []
    if not indices:
        return runs
    run_start = previous = indices[0]
    for index in indices[1:]:
        if index == previous + 1:
            previous = index
            continue
        runs.append((run_start, previous + 1))
        run_start = previous = index
    runs.append((run_start, previous + 1))
    return runs


def _minutes_by_day(start: datetime, end: datetime) -> dict[date, int]:
    first = minute_index(start)
    last = minute_index(end)
    counts: dict[date, int] = {}
    for index in range(first, last):
        day = minute_datetime(index).date()
        counts[day] = counts.get(day, 0) + 1
    return counts


def _pair_downtime_markers(
    events: Sequence[RawQueueEvent],
) -> list[tuple[datetime, datetime]]:
    markers = [
        event for event in events if event.kind == DOWNTIME and event.downtime_phase
    ]
    markers.sort(key=_event_sort_key)
    ranges: list[tuple[datetime, datetime]] = []
    pending_start: datetime | None = None
    for event in markers:
        moment = event.timestamp or event.start or event.sort_time
        if event.downtime_phase == "start":
            if pending_start is None:
                pending_start = moment
        else:
            if pending_start is not None:
                ranges.append((pending_start, moment))
                pending_start = None
    if pending_start is not None:
        ranges.append((pending_start, pending_start + timedelta(minutes=1)))
    return ranges


def _resolve_segment(
    request_id: str,
    segment_key: str | int,
    events: Sequence[RawQueueEvent],
) -> ResolvedSegment:
    ordered = sorted(events, key=_event_sort_key)

    opening_times = [
        event.sort_time for event in ordered if event.kind in (START, REOPEN)
    ]
    completion_times = [
        event.timestamp or event.end or event.sort_time
        for event in ordered
        if event.kind == COMPLETE
    ]
    interval_starts = [event.start for event in ordered if event.start is not None]
    interval_ends = [event.end for event in ordered if event.end is not None]

    if opening_times:
        span_start = min(opening_times)
    elif interval_starts:
        span_start = min(interval_starts)
    else:
        span_start = min(event.sort_time for event in ordered)

    if completion_times:
        span_end = max(completion_times)
    elif interval_ends:
        span_end = max(interval_ends)
    else:
        span_end = max(event.sort_time for event in ordered)

    if span_end < span_start:
        span_start, span_end = span_end, span_start

    first_index = minute_index(span_start)
    last_index = max(minute_index(span_end), first_index + 1)
    states: dict[int, str] = {
        index: BUCKET_GAP for index in range(first_index, last_index)
    }

    for event in ordered:
        if event.kind == GAP and event.interval() is not None:
            gap_start, gap_end = event.interval()
            _mark_range(states, gap_start, gap_end, BUCKET_GAP)

    for event in ordered:
        interval = event.interval()
        if event.kind in (COVERAGE, EVIDENCE):
            if interval is not None:
                _mark_range(states, interval[0], interval[1], BUCKET_EVIDENCE)
            elif event.timestamp is not None:
                _mark_range(
                    states,
                    event.timestamp,
                    event.timestamp + timedelta(minutes=1),
                    BUCKET_EVIDENCE,
                )

    for event in ordered:
        if event.kind in (START, REOPEN) and event.timestamp is not None:
            _mark_range(
                states,
                event.timestamp,
                event.timestamp + timedelta(minutes=1),
                BUCKET_EVIDENCE,
            )
    if completion_times:
        states[last_index - 1] = BUCKET_EVIDENCE

    downtime_ranges: list[tuple[datetime, datetime]] = []
    for event in ordered:
        if event.kind == DOWNTIME and event.downtime_phase is None:
            interval = event.interval()
            if interval is not None:
                downtime_ranges.append(interval)
    downtime_ranges.extend(_pair_downtime_markers(ordered))
    for range_start, range_end in downtime_ranges:
        _mark_range(states, range_start, range_end, BUCKET_DOWNTIME)

    evidence_runs = [
        CorroboratedRun(
            minute_datetime(start_index),
            minute_datetime(end_index),
            end_index - start_index,
        )
        for start_index, end_index in _runs_from_buckets(states, BUCKET_EVIDENCE)
    ]
    gap_runs = [
        UnprovableInterval(
            request_id=request_id,
            segment_no=segment_key,
            start=minute_datetime(start_index),
            end=minute_datetime(end_index),
            minutes=end_index - start_index,
        )
        for start_index, end_index in _runs_from_buckets(states, BUCKET_GAP)
    ]
    downtime_runs_out = [
        DowntimeRun(
            start=minute_datetime(start_index),
            end=minute_datetime(end_index),
            minutes=end_index - start_index,
        )
        for start_index, end_index in _runs_from_buckets(states, BUCKET_DOWNTIME)
    ]

    valid_minutes = sum(run.minutes for run in evidence_runs)
    downtime_minutes = sum(run.minutes for run in downtime_runs_out)
    unproven_minutes = sum(item.minutes for item in gap_runs)
    nominal_minutes = last_index - first_index

    return ResolvedSegment(
        request_id=request_id,
        segment_no=segment_key,
        start=span_start,
        end=span_end,
        nominal_minutes=nominal_minutes,
        valid_minutes=valid_minutes,
        downtime_minutes=downtime_minutes,
        unproven_minutes=unproven_minutes,
        corroborated_runs=tuple(evidence_runs),
        downtime_runs=tuple(downtime_runs_out),
        unprovable_intervals=tuple(gap_runs),
    )


def _assign_segment_keys(
    events: Sequence[RawQueueEvent],
) -> dict[Any, list[RawQueueEvent]]:
    groups: dict[Any, list[RawQueueEvent]] = {}
    order: list[Any] = []
    active_key: Any = None
    completed_keys: set[Any] = set()
    derived_counter = 0

    def register(key: Any) -> Any:
        if key not in groups:
            groups[key] = []
            order.append(key)
        return key

    for event in sorted(events, key=_event_sort_key):
        explicit_key = (
            ("segment", event.segment_no) if event.segment_no is not None else None
        )

        if event.kind in (START, REOPEN):
            if event.kind == REOPEN:
                opens_new = active_key is not None and active_key in completed_keys
            else:
                opens_new = active_key is None or active_key in completed_keys

            if opens_new:
                if explicit_key is not None and explicit_key not in completed_keys:
                    key = register(explicit_key)
                elif explicit_key is not None:
                    derived_counter += 1
                    key = register(
                        ("segment", f"{event.segment_no}#reopen-{derived_counter}")
                    )
                else:
                    derived_counter += 1
                    key = register(("derived", derived_counter))
                active_key = key
            elif explicit_key is not None:
                key = register(explicit_key)
                active_key = key
            elif active_key is not None:
                key = active_key
            else:
                derived_counter += 1
                key = register(("derived", derived_counter))
                active_key = key
        elif event.kind == COMPLETE:
            if explicit_key is not None:
                key = register(explicit_key)
                active_key = key
            elif active_key is not None:
                key = active_key
            else:
                derived_counter += 1
                key = register(("derived", derived_counter))
                active_key = key
            groups[key].append(event)
            completed_keys.add(key)
            continue
        else:
            if explicit_key is not None:
                key = register(explicit_key)
                if active_key is None:
                    active_key = key
            elif active_key is not None:
                key = active_key
            else:
                derived_counter += 1
                key = register(("derived", derived_counter))
                active_key = key

        groups[key].append(event)

    return {key: groups[key] for key in order}


def _public_segment_key(key: Any) -> str | int:
    if isinstance(key, tuple):
        if key[0] == "segment":
            return key[1]
        if key[0] == "derived":
            return key[1]
    return key


def resolve_request(
    request_id: str, events: Iterable[RawQueueEvent]
) -> list[ResolvedSegment]:
    """Resolve all independent segments of one stable request."""
    event_list = list(events)
    groups = _assign_segment_keys(event_list)
    segments = [
        _resolve_segment(request_id, _public_segment_key(key), group_events)
        for key, group_events in groups.items()
    ]
    segments.sort(
        key=lambda segment: (
            segment.start,
            str(segment.request_id),
            str(segment.segment_no),
        )
    )
    return segments


def assemble_report(segments: Sequence[ResolvedSegment]) -> QueueReport:
    """Aggregate resolved segments into the four queryable report outputs."""
    report = QueueReport()

    for segment in segments:
        report.segments.append(segment)

        for run in segment.corroborated_runs:
            for day, minutes in _minutes_by_day(run.start, run.end).items():
                report.daily_valid_minutes[day] = (
                    report.daily_valid_minutes.get(day, 0) + minutes
                )

        for run in segment.downtime_runs:
            for day, minutes in _minutes_by_day(run.start, run.end).items():
                report.daily_downtime_minutes[day] = (
                    report.daily_downtime_minutes.get(day, 0) + minutes
                )

        for interval in segment.unprovable_intervals:
            report.unprovable_intervals.append(interval)
            for day, minutes in _minutes_by_day(interval.start, interval.end).items():
                report.daily_unproven_minutes[day] = (
                    report.daily_unproven_minutes.get(day, 0) + minutes
                )

        start_day = segment.start.date()
        detail = DayRequestDetail(
            day=start_day,
            request_id=segment.request_id,
            segment_no=segment.segment_no,
            valid_minutes=segment.valid_minutes,
            downtime_minutes=segment.downtime_minutes,
            unproven_minutes=segment.unproven_minutes,
        )
        report.day_details.append(detail)

        start_month = month_key(start_day)
        report.monthly_independent_wait_counts[start_month] = (
            report.monthly_independent_wait_counts.get(start_month, 0) + 1
        )
        report.monthly_longest_corroborated[start_month] = max(
            report.monthly_longest_corroborated.get(start_month, 0),
            segment.longest_corroborated_minutes,
        )

    for day, minutes in report.daily_valid_minutes.items():
        month = month_key(day)
        report.monthly_valid_minutes[month] = (
            report.monthly_valid_minutes.get(month, 0) + minutes
        )
    for day, minutes in report.daily_downtime_minutes.items():
        month = month_key(day)
        report.monthly_downtime_minutes[month] = (
            report.monthly_downtime_minutes.get(month, 0) + minutes
        )
    for day, minutes in report.daily_unproven_minutes.items():
        month = month_key(day)
        report.monthly_unproven_minutes[month] = (
            report.monthly_unproven_minutes.get(month, 0) + minutes
        )

    longest: CorroboratedWait | None = None
    for segment in report.segments:
        for run in segment.corroborated_runs:
            candidate = CorroboratedWait(
                start=run.start,
                end=run.end,
                minutes=run.minutes,
                request_id=segment.request_id,
                segment_no=segment.segment_no,
            )
            if (
                longest is None
                or candidate.minutes > longest.minutes
                or (
                    candidate.minutes == longest.minutes
                    and (
                        candidate.start,
                        candidate.request_id,
                        str(candidate.segment_no),
                    )
                    < (longest.start, longest.request_id, str(longest.segment_no))
                )
            ):
                longest = candidate
    report.longest_corroborated_wait = longest

    report.unprovable_intervals.sort(
        key=lambda item: (item.start, item.request_id, str(item.segment_no))
    )
    report.day_details.sort(
        key=lambda detail: (detail.day, detail.request_id, str(detail.segment_no))
    )

    days: set[date] = set(report.daily_valid_minutes)
    days.update(report.daily_downtime_minutes)
    days.update(report.daily_unproven_minutes)
    days.update(segment.start.date() for segment in report.segments)
    wait_count_by_day: dict[date, int] = {}
    for segment in report.segments:
        day = segment.start.date()
        wait_count_by_day[day] = wait_count_by_day.get(day, 0) + 1

    details_by_day: dict[date, list[DayRequestDetail]] = {}
    for detail in report.day_details:
        details_by_day.setdefault(detail.day, []).append(detail)

    for day in sorted(days):
        day_report = DayReport(
            day=day,
            valid_minutes=report.daily_valid_minutes.get(day, 0),
            downtime_minutes=report.daily_downtime_minutes.get(day, 0),
            unproven_minutes=report.daily_unproven_minutes.get(day, 0),
            wait_count=wait_count_by_day.get(day, 0),
            details=sorted(
                details_by_day.get(day, []),
                key=lambda detail: (detail.request_id, str(detail.segment_no)),
            ),
        )
        report.day_reports[day] = day_report

    months: set[str] = set(report.monthly_independent_wait_counts)
    months.update(report.monthly_valid_minutes)
    months.update(report.monthly_unproven_minutes)
    intervals_by_month: dict[str, list[UnprovableInterval]] = {}
    for interval in report.unprovable_intervals:
        intervals_by_month.setdefault(month_key(interval.start.date()), []).append(
            interval
        )

    for month in sorted(months):
        month_days = [
            day_report
            for day, day_report in sorted(report.day_reports.items())
            if month_key(day) == month
        ]
        month_report = MonthReport(
            month=month,
            independent_wait_count=report.monthly_independent_wait_counts.get(month, 0),
            valid_minutes=report.monthly_valid_minutes.get(month, 0),
            downtime_minutes=report.monthly_downtime_minutes.get(month, 0),
            unproven_minutes=report.monthly_unproven_minutes.get(month, 0),
            longest_corroborated_minutes=report.monthly_longest_corroborated.get(
                month, 0
            ),
            days=month_days,
            unprovable_intervals=intervals_by_month.get(month, []),
        )
        report.month_reports[month] = month_report

    return report


class QueueReportBuilder:
    """Collect raw shard events and build a deterministic :class:`QueueReport`.

    Parameters
    ----------
    events:
        Optional iterable of event mappings or :class:`RawQueueEvent`.
    timezone:
        Timezone used to interpret aware timestamps and to define calendar
        day boundaries.  Naive timestamps are treated as wall-clock times in
        this timezone.  Defaults to UTC.
    """

    def __init__(
        self,
        events: Iterable[Any] | None = None,
        *,
        timezone_: timezone | None = None,
    ) -> None:
        self.timezone = timezone_ or timezone.utc
        self._events: list[RawQueueEvent] = []
        self._signatures: set[str] = set()
        if events is not None:
            self.add_events(events)

    def add_event(self, event: Any, *, shard: str | None = None) -> QueueReportBuilder:
        normalized = parse_event(event, shard=shard, timezone_=self.timezone)
        dedup_key = normalized.event_id or normalized.signature
        if dedup_key in self._signatures:
            return self
        self._signatures.add(dedup_key)
        self._events.append(normalized)
        return self

    def add_events(
        self, events: Iterable[Any], *, shard: str | None = None
    ) -> QueueReportBuilder:
        for event in events:
            self.add_event(event, shard=shard)
        return self

    def add_shard(self, events: Iterable[Any], shard_id: str) -> QueueReportBuilder:
        """Add one collection shard; shard size and order do not affect results."""
        return self.add_events(events, shard=shard_id)

    def build(self) -> QueueReport:
        by_request: dict[str, list[RawQueueEvent]] = {}
        for event in self._events:
            by_request.setdefault(event.request_id, []).append(event)
        segments: list[ResolvedSegment] = []
        for request_id in sorted(by_request):
            segments.extend(resolve_request(request_id, by_request[request_id]))
        return assemble_report(segments)


def build_queue_report(
    events: Iterable[Any],
    *,
    timezone_: timezone | None = None,
) -> QueueReport:
    """Build a :class:`QueueReport` from an iterable of raw queue events."""
    return QueueReportBuilder(events, timezone_=timezone_).build()


class QueueReportStore:
    """Incremental report store with scoped request recomputation.

    Raw events are kept per stable request.  Ingesting or supplementing
    events only re-resolves the affected requests; monthly reports that were
    explicitly issued are frozen snapshots and are never rescanned.
    """

    def __init__(self, *, timezone_: timezone | None = None) -> None:
        self.timezone = timezone_ or timezone.utc
        self._events_by_request: dict[str, list[RawQueueEvent]] = {}
        self._signatures_by_request: dict[str, set[str]] = {}
        self._segments_by_request: dict[str, list[ResolvedSegment]] = {}
        self._month_status: dict[str, str] = {}
        self._month_revision: dict[str, int] = {}
        self._issued_month_reports: dict[str, MonthReport] = {}
        self._day_status: dict[date, str] = {}

    def ingest(
        self, events: Iterable[Any], *, shard_id: str | None = None
    ) -> list[str]:
        """Append raw events and recompute only the touched requests."""
        affected: list[str] = []
        for raw_event in events:
            event = parse_event(raw_event, shard=shard_id, timezone_=self.timezone)
            signatures = self._signatures_by_request.setdefault(event.request_id, set())
            dedup_key = event.event_id or event.signature
            if dedup_key in signatures:
                continue
            signatures.add(dedup_key)
            self._events_by_request.setdefault(event.request_id, []).append(event)
            if event.request_id not in affected:
                affected.append(event.request_id)

        for request_id in affected:
            self._segments_by_request[request_id] = resolve_request(
                request_id, self._events_by_request[request_id]
            )

        for request_id in affected:
            for segment in self._segments_by_request.get(request_id, []):
                month = month_key(segment.start.date())
                if self._month_status.get(month) == "issued":
                    self._month_revision[month] = self._month_revision.get(month, 1) + 1
        return sorted(affected)

    def supplement(
        self,
        request_id: str,
        events: Iterable[Any],
        *,
        shard_id: str | None = None,
    ) -> MonthReport:
        """Add late evidence for one request and return its start-month report."""
        normalized_events = []
        for raw_event in events:
            event = parse_event(raw_event, shard=shard_id, timezone_=self.timezone)
            if event.request_id != request_id:
                event = RawQueueEvent(
                    request_id=request_id,
                    kind=event.kind,
                    timestamp=event.timestamp,
                    start=event.start,
                    end=event.end,
                    segment_no=event.segment_no,
                    display_id=event.display_id,
                    shard=event.shard,
                    event_id=event.event_id,
                    downtime_phase=event.downtime_phase,
                    signature=event.signature,
                )
            normalized_events.append(event)

        affected = self.ingest(normalized_events, shard_id=shard_id)
        if request_id not in affected and request_id not in self._segments_by_request:
            self._segments_by_request[request_id] = resolve_request(
                request_id, self._events_by_request.get(request_id, [])
            )

        segment = self._segments_by_request[request_id][0]
        month = month_key(segment.start.date())
        return self.monthly_report(month)

    def reopen_day(self, day: date | str) -> DayReport:
        """Reopen a daily report that had temporary missing ranges."""
        if isinstance(day, str):
            day = date.fromisoformat(day)
        self._day_status[day] = "reopened"
        report = self.snapshot()
        day_report = report.day_reports.get(day)
        if day_report is None:
            day_report = DayReport(day=day, status="reopened")
        else:
            day_report.status = "reopened"
        return day_report

    def reopen_month(self, month: str) -> None:
        self._month_status[month] = "reopened"

    def issue_month(self, month: str) -> MonthReport:
        """Freeze the current monthly report as an issued report."""
        report = self.snapshot()
        month_report = report.month_reports.get(month)
        if month_report is None:
            raise KeyError(f"No data for month {month!r}")
        month_report.status = "issued"
        month_report.revision = self._month_revision.get(month, 1)
        self._month_status[month] = "issued"
        self._issued_month_reports[month] = month_report
        return month_report

    def monthly_report(self, month: str, *, issued: bool = False) -> MonthReport:
        if issued and month in self._issued_month_reports:
            return self._issued_month_reports[month]
        report = self.snapshot()
        if month not in report.month_reports:
            return MonthReport(
                month=month, status=self._month_status.get(month, "draft")
            )
        month_report = report.month_reports[month]
        month_report.status = self._month_status.get(month, "draft")
        month_report.revision = self._month_revision.get(month, 1)
        return month_report

    def daily_report(self, day: date | str) -> DayReport:
        if isinstance(day, str):
            day = date.fromisoformat(day)
        report = self.snapshot()
        day_report = report.day_reports.get(day)
        if day_report is None:
            return DayReport(day=day, status=self._day_status.get(day, "draft"))
        day_report.status = self._day_status.get(day, day_report.status)
        return day_report

    def snapshot(self) -> QueueReport:
        segments: list[ResolvedSegment] = []
        for request_id in sorted(self._segments_by_request):
            segments.extend(self._segments_by_request[request_id])
        segments.sort(
            key=lambda segment: (
                segment.start,
                segment.request_id,
                str(segment.segment_no),
            )
        )
        return assemble_report(segments)


QueueDailyReport = QueueReport
QueueWaitReport = QueueReport
QueueReportAnalyzer = QueueReportBuilder
QueueDailyReportBuilder = QueueReportBuilder
QueueEvent = RawQueueEvent
aggregate_queue_events = build_queue_report
build_daily_queue_report = build_queue_report
