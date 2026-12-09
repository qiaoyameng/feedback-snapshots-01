"""值班维修周报的领域模型与统计口径。

关键语义（对应题面验收点）：

- 每张维修单是一条独立明细；同一分钟的 A、B 两单不得合并，各自保留
  工单 ID 与原件编号。
- ``duration == 0`` 表示“确实报了零”的实测耗时，是有效数据点；
  ``duration is None`` 表示“已列计划但未取得读数”，单元格留空。
- 日报提交状态 ``not_submitted`` 表示“当天根本没交”，与“实报零”不同：
  日中位为空、图表源值为空（折线缺口），而不是 0 点。
- 覆盖率 = 取得读数的工单数 / 当期已列计划工单数，分母以明细登记为准，
  未交日报的日期不臆造计划数。
- 日中位 = 当日实测耗时的中位数；周中位 = 该周全量实测耗时池的中位数。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from statistics import median
from typing import Any, Optional


class SubmissionStatus(str, Enum):
    """日报提交状态。"""

    SUBMITTED = "submitted"  # 当天已交日报
    NOT_SUBMITTED = "not_submitted"  # 当天根本没交日报
    NO_SCHEDULE = "no_schedule"  # 当天无值班排班


class TicketState(str, Enum):
    """维修单读数状态。"""

    MEASURED = "measured"  # 已取得读数（耗时可以是 0）
    PLANNED_NO_READING = "planned_no_reading"  # 已列计划，未取得读数


WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def weekday_label(day: str) -> str:
    """返回 ISO 日期对应的中文星期标签。"""
    return WEEKDAY_LABELS[date.fromisoformat(day).weekday()]


def iso_week_id(day: str) -> str:
    """返回 ``YYYY-Www`` 形式的 ISO 周编号。"""
    iso_year, iso_week, _ = date.fromisoformat(day).isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def monday_of_week(week_id: str) -> str:
    """根据 ``YYYY-Www`` 返回该周周一的 ISO 日期。"""
    year_text, week_text = week_id.split("-W")
    monday = date.fromisocalendar(int(year_text), int(week_text), 1)
    return monday.isoformat()


def week_date_range(week_id: str) -> tuple[str, str]:
    """返回 ISO 周的（周一, 周日）日期字符串。"""
    monday = date.fromisoformat(monday_of_week(week_id))
    sunday = monday + timedelta(days=6)
    return monday.isoformat(), sunday.isoformat()


def week_dates(week_id: str) -> list[str]:
    """返回 ISO 周内 7 天的日期字符串。"""
    monday = date.fromisoformat(monday_of_week(week_id))
    return [(monday + timedelta(days=offset)).isoformat() for offset in range(7)]


def median_value(values: list[int]) -> Optional[int | float]:
    """中位数；偶数个样本取中间两者平均，整数结果归一为 int。"""
    if not values:
        return None
    result = median(values)
    if isinstance(result, float) and result.is_integer():
        return int(result)
    return result


@dataclass
class Correction:
    """一次日报补签/改期的审批轨迹。"""

    signoff_id: str
    approved_at: str
    reason: str
    from_date: str
    to_date: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Correction":
        return cls(**data)


@dataclass
class Ticket:
    """一张值班维修单（工作簿“维修明细”的一行，也是可追溯的原件条目）。"""

    ticket_id: str
    original_doc_id: str
    source_doc: str
    service_date: str
    original_time: str
    minute_key: str
    item: str
    state: TicketState
    duration: Optional[int]
    planned: bool = True
    correction: Optional[Correction] = None
    note: str = ""

    @property
    def has_reading(self) -> bool:
        """是否取得了读数；显式的 0 也算取得。"""
        return self.state == TicketState.MEASURED and self.duration is not None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["state"] = self.state.value
        if self.correction is not None:
            data["correction"] = self.correction.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Ticket":
        payload = dict(data)
        payload["state"] = TicketState(payload["state"])
        correction = payload.get("correction")
        payload["correction"] = Correction.from_dict(correction) if correction else None
        return cls(**payload)


@dataclass
class DayPartition:
    """某一天的日报分区：提交状态 + 当天全部维修单。"""

    day: str
    submission: SubmissionStatus
    tickets: list[Ticket] = field(default_factory=list)
    note: str = ""

    @property
    def weekday(self) -> str:
        return weekday_label(self.day)

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "submission": self.submission.value,
            "note": self.note,
            "tickets": [ticket.to_dict() for ticket in self.tickets],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DayPartition":
        return cls(
            day=data["day"],
            submission=SubmissionStatus(data["submission"]),
            note=data.get("note", ""),
            tickets=[Ticket.from_dict(item) for item in data.get("tickets", [])],
        )


@dataclass
class DayStats:
    """单日统计口径结果；不可计算的指标为 ``None``。"""

    day: str
    weekday: str
    submission: str
    planned: Optional[int]
    measured: Optional[int]
    coverage_num: Optional[int]
    coverage_den: Optional[int]
    durations: list[int]
    median: Optional[int | float]
    zero_count: int
    no_reading_count: int
    chart_value: Optional[int | float]

    @property
    def coverage_text(self) -> str:
        if self.coverage_num is None or self.coverage_den is None:
            return "—"
        return f"{self.coverage_num}/{self.coverage_den}"

    @property
    def coverage_ratio(self) -> Optional[float]:
        if not self.coverage_den:
            return None
        return self.coverage_num / self.coverage_den

    def to_rollup_row(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "weekday": self.weekday,
            "submission": self.submission,
            "planned": self.planned,
            "measured": self.measured,
            "coverage_num": self.coverage_num,
            "coverage_den": self.coverage_den,
            "durations": list(self.durations),
            "median": self.median,
            "zero_count": self.zero_count,
            "no_reading_count": self.no_reading_count,
            "chart_value": self.chart_value,
        }


def compute_day_stats(day_partition: DayPartition) -> DayStats:
    """从当天明细独立计算覆盖与中位耗时。"""
    if day_partition.submission != SubmissionStatus.SUBMITTED:
        return DayStats(
            day=day_partition.day,
            weekday=day_partition.weekday,
            submission=day_partition.submission.value,
            planned=None,
            measured=None,
            coverage_num=None,
            coverage_den=None,
            durations=[],
            median=None,
            zero_count=0,
            no_reading_count=0,
            chart_value=None,
        )

    tickets = day_partition.tickets
    planned = len(tickets)
    measured_tickets = [ticket for ticket in tickets if ticket.has_reading]
    durations = [int(ticket.duration) for ticket in measured_tickets]
    no_reading_count = planned - len(measured_tickets)
    zero_count = durations.count(0)
    median = median_value(durations)

    return DayStats(
        day=day_partition.day,
        weekday=day_partition.weekday,
        submission=SubmissionStatus.SUBMITTED.value,
        planned=planned,
        measured=len(measured_tickets),
        coverage_num=len(measured_tickets),
        coverage_den=planned,
        durations=sorted(durations),
        median=median,
        zero_count=zero_count,
        no_reading_count=no_reading_count,
        chart_value=median,
    )


@dataclass
class WeekStats:
    """单周汇总：日统计行 + 全周池化口径。"""

    week_id: str
    monday: str
    sunday: str
    day_stats: list[DayStats]
    planned: int
    measured: int
    durations: list[int]
    median: Optional[int | float]

    @property
    def coverage_text(self) -> str:
        return f"{self.measured}/{self.planned}"

    @property
    def coverage_ratio(self) -> float:
        return self.measured / self.planned if self.planned else 0.0


def compute_week_stats(week_id: str, day_partitions: list[DayPartition]) -> WeekStats:
    """按 ISO 周聚合日分区；周中位使用全周实测耗时池。"""
    monday, sunday = week_date_range(week_id)
    in_week = [
        partition for partition in day_partitions if monday <= partition.day <= sunday
    ]
    day_stats = [compute_day_stats(partition) for partition in in_week]

    planned = sum(row.planned or 0 for row in day_stats)
    measured = sum(row.measured or 0 for row in day_stats)
    durations = sorted(value for row in day_stats for value in row.durations)

    return WeekStats(
        week_id=week_id,
        monday=monday,
        sunday=sunday,
        day_stats=day_stats,
        planned=planned,
        measured=measured,
        durations=durations,
        median=median_value(durations),
    )


@dataclass
class WeekRollup:
    """周汇总滚动表：补签时只更新受影响的日行，不必打开无关日期分区。"""

    week_id: str
    monday: str
    sunday: str
    day_rows: list[dict[str, Any]] = field(default_factory=list)
    planned: Optional[int] = None
    measured: Optional[int] = None
    durations: list[int] = field(default_factory=list)
    median: Optional[int | float] = None
    note: str = ""

    @classmethod
    def from_week_stats(cls, week_stats: WeekStats, note: str = "") -> "WeekRollup":
        rollup = cls(
            week_id=week_stats.week_id,
            monday=week_stats.monday,
            sunday=week_stats.sunday,
            day_rows=[row.to_rollup_row() for row in week_stats.day_stats],
            note=note,
        )
        rollup.recompute_totals()
        return rollup

    def recompute_totals(self) -> None:
        self.planned = sum(row.get("planned") or 0 for row in self.day_rows)
        self.measured = sum(row.get("measured") or 0 for row in self.day_rows)
        self.durations = sorted(
            value for row in self.day_rows for value in row.get("durations", [])
        )
        self.median = median_value(self.durations)

    def update_day_row(self, day_stats: DayStats) -> None:
        for index, row in enumerate(self.day_rows):
            if row["day"] == day_stats.day:
                self.day_rows[index] = day_stats.to_rollup_row()
                self.recompute_totals()
                return
        self.day_rows.append(day_stats.to_rollup_row())
        self.day_rows.sort(key=lambda row: row["day"])
        self.recompute_totals()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WeekRollup":
        return cls(**data)


def parse_clock(value: str) -> datetime:
    """解析样件中使用的 ISO 时间字符串。"""
    return datetime.fromisoformat(value)
