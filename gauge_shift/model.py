"""班次 Gauge 对账的领域模型。

核心概念：

- :class:`Reading`：某一路观测源签过的 Gauge 值及其**有效时段**。
  一个值在 ``[start, end)`` 内代表真实积压水平，与该时段内抓取了
  多少行采样无关——这是消除采样频率偏差的关键。
- :class:`StopInterval`：站点明确申报的停采区间。停采是“无观测”，
  绝不能当成数值 0 参与平均。
- :class:`Confirmation`：新收到的签认/裁决，只覆盖它声明的时间窗；
  新版本据此改变对应覆盖窗的归类，旧版本快照保持不变。
- :class:`Segment`：把班次按所有证据端点切出的原子时间片，每片给出
  唯一归类（已确认 / 两源冲突待核 / 明确停采 / 无覆盖）以及并列证据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from fractions import Fraction
from typing import Any, Iterable

from .timeutil import fraction_text, parse_fraction, parse_time, to_iso


class SegmentStatus(str, Enum):
    """原子时间片的归类。"""

    CONFIRMED = "confirmed"
    PENDING_CONFLICT = "pending_conflict"
    STOPPED = "stopped"
    UNCOVERED = "uncovered"

    @property
    def label_zh(self) -> str:
        return _STATUS_LABELS_ZH[self]


_STATUS_LABELS_ZH = {
    SegmentStatus.CONFIRMED: "已确认",
    SegmentStatus.PENDING_CONFLICT: "待核(两源相冲)",
    SegmentStatus.STOPPED: "明确停采",
    SegmentStatus.UNCOVERED: "无观测覆盖",
}

PENDING_KIND_CONFLICT = "conflict"
PENDING_KIND_STOP = "stopped"
PENDING_KIND_UNCOVERED = "uncovered"


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    return parse_time(value)


def _frac(value: Any) -> Fraction | None:
    if value is None:
        return None
    return parse_fraction(value)


@dataclass(frozen=True)
class Source:
    """一路实际观测源（如某库区的一套采集链路）。"""

    source_id: str
    name: str = ""
    zone: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"source_id": self.source_id, "name": self.name, "zone": self.zone}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Source":
        return cls(
            source_id=data["source_id"],
            name=data.get("name", ""),
            zone=data.get("zone", ""),
        )


@dataclass(frozen=True)
class Reading:
    """签过值的 Gauge 读数及其有效时段 ``[start, end)``。"""

    reading_id: str
    device_id: str
    source_id: str
    value: Fraction
    start: datetime
    end: datetime
    signed_at: datetime | None = None
    evidence_code: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"读数 {self.reading_id} 的有效时段必须为正区间")
        if not isinstance(self.value, Fraction):
            object.__setattr__(self, "value", parse_fraction(self.value))

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    def to_dict(self) -> dict[str, Any]:
        return {
            "reading_id": self.reading_id,
            "device_id": self.device_id,
            "source_id": self.source_id,
            "value": fraction_text(self.value),
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "signed_at": to_iso(self.signed_at) if self.signed_at else None,
            "evidence_code": self.evidence_code,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Reading":
        return cls(
            reading_id=data["reading_id"],
            device_id=data["device_id"],
            source_id=data["source_id"],
            value=_frac(data["value"]),
            start=_dt(data["start"]),
            end=_dt(data["end"]),
            signed_at=_dt(data.get("signed_at")),
            evidence_code=data.get("evidence_code", ""),
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class StopInterval:
    """设备在某源上的明确停采区间。"""

    stop_id: str
    device_id: str
    source_id: str
    start: datetime
    end: datetime
    reason: str = ""
    signed_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"停采 {self.stop_id} 的区间必须为正区间")

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    def to_dict(self) -> dict[str, Any]:
        return {
            "stop_id": self.stop_id,
            "device_id": self.device_id,
            "source_id": self.source_id,
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "reason": self.reason,
            "signed_at": to_iso(self.signed_at) if self.signed_at else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StopInterval":
        return cls(
            stop_id=data["stop_id"],
            device_id=data["device_id"],
            source_id=data["source_id"],
            start=_dt(data["start"]),
            end=_dt(data["end"]),
            reason=data.get("reason", ""),
            signed_at=_dt(data.get("signed_at")),
        )


@dataclass(frozen=True)
class Confirmation:
    """新收到的签认裁决。

    给 ``value`` 表示直接裁决该窗采用此值；给 ``source_id`` 表示采信
    某一路在该窗内的签认读数。两者都为空时仅表示该窗已被签认覆盖
    （不改变数值归类）。
    """

    confirmation_id: str
    device_id: str
    start: datetime
    end: datetime
    value: Fraction | None = None
    source_id: str | None = None
    confirmed_at: datetime | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"确认 {self.confirmation_id} 的覆盖窗必须为正区间")
        if self.value is not None and not isinstance(self.value, Fraction):
            object.__setattr__(self, "value", parse_fraction(self.value))

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmation_id": self.confirmation_id,
            "device_id": self.device_id,
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "value": fraction_text(self.value),
            "source_id": self.source_id,
            "confirmed_at": to_iso(self.confirmed_at) if self.confirmed_at else None,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Confirmation":
        return cls(
            confirmation_id=data["confirmation_id"],
            device_id=data["device_id"],
            start=_dt(data["start"]),
            end=_dt(data["end"]),
            value=_frac(data.get("value")),
            source_id=data.get("source_id"),
            confirmed_at=_dt(data.get("confirmed_at")),
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class Shift:
    """一个班次跨度，允许跨自然日（如夜班 20:00~次日 08:00）。"""

    shift_id: str
    start: datetime
    end: datetime
    name: str = ""

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"班次 {self.shift_id} 的结束必须晚于开始")

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end

    def to_dict(self) -> dict[str, Any]:
        return {
            "shift_id": self.shift_id,
            "name": self.name,
            "start": to_iso(self.start),
            "end": to_iso(self.end),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Shift":
        return cls(
            shift_id=data["shift_id"],
            start=_dt(data["start"]),
            end=_dt(data["end"]),
            name=data.get("name", ""),
        )


@dataclass(frozen=True)
class EvidenceItem:
    """时间片上的一条并列证据（某路读数 / 停采 / 确认）。"""

    kind: str
    ref_id: str
    source_id: str | None
    start: datetime
    end: datetime
    value: Fraction | None = None
    signed_at: datetime | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref_id": self.ref_id,
            "source_id": self.source_id,
            "value": fraction_text(self.value),
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "signed_at": to_iso(self.signed_at) if self.signed_at else None,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvidenceItem":
        return cls(
            kind=data["kind"],
            ref_id=data["ref_id"],
            source_id=data.get("source_id"),
            start=_dt(data["start"]),
            end=_dt(data["end"]),
            value=_frac(data.get("value")),
            signed_at=_dt(data.get("signed_at")),
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class Segment:
    """原子时间片对账结果，是明细（detail）的一行。"""

    segment_id: str
    shift_id: str
    device_id: str
    start: datetime
    end: datetime
    status: SegmentStatus
    value: Fraction | None
    source_ids: tuple[str, ...]
    evidence: tuple[EvidenceItem, ...] = field(default_factory=tuple)
    resolved_by: str | None = None

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    @property
    def minutes(self) -> Fraction:
        return Fraction(self.seconds, 60)

    @property
    def parent_reading_ids(self) -> tuple[str, ...]:
        return tuple(item.ref_id for item in self.evidence if item.kind == "reading")

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "shift_id": self.shift_id,
            "device_id": self.device_id,
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "seconds": self.seconds,
            "minutes_exact": fraction_text(self.minutes),
            "status": self.status.value,
            "status_zh": self.status.label_zh,
            "value": fraction_text(self.value),
            "source_ids": list(self.source_ids),
            "resolved_by": self.resolved_by,
            "parent_reading_ids": list(self.parent_reading_ids),
            "evidence": [item.to_dict() for item in self.evidence],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Segment":
        return cls(
            segment_id=data["segment_id"],
            shift_id=data["shift_id"],
            device_id=data["device_id"],
            start=_dt(data["start"]),
            end=_dt(data["end"]),
            status=SegmentStatus(data["status"]),
            value=_frac(data.get("value")),
            source_ids=tuple(data.get("source_ids", [])),
            evidence=tuple(EvidenceItem.from_dict(item) for item in data.get("evidence", [])),
            resolved_by=data.get("resolved_by"),
        )


@dataclass(frozen=True)
class PendingInterval:
    """合并相邻同类原子片得到的待核 / 停采 / 无覆盖区间。"""

    interval_id: str
    shift_id: str
    device_id: str
    kind: str
    start: datetime
    end: datetime
    segment_ids: tuple[str, ...]
    evidence: tuple[EvidenceItem, ...] = field(default_factory=tuple)
    values: tuple[Fraction, ...] = field(default_factory=tuple)

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    @property
    def minutes(self) -> Fraction:
        return Fraction(self.seconds, 60)

    @property
    def label_zh(self) -> str:
        return {
            PENDING_KIND_CONFLICT: "并列待核(两源证据)",
            PENDING_KIND_STOP: "明确停采区间",
            PENDING_KIND_UNCOVERED: "无证据覆盖区间",
        }[self.kind]

    def to_dict(self) -> dict[str, Any]:
        return {
            "interval_id": self.interval_id,
            "shift_id": self.shift_id,
            "device_id": self.device_id,
            "kind": self.kind,
            "label_zh": self.label_zh,
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "seconds": self.seconds,
            "minutes_exact": fraction_text(self.minutes),
            "segment_ids": list(self.segment_ids),
            "values": [fraction_text(value) for value in self.values],
            "evidence": [item.to_dict() for item in self.evidence],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingInterval":
        return cls(
            interval_id=data["interval_id"],
            shift_id=data["shift_id"],
            device_id=data["device_id"],
            kind=data["kind"],
            start=_dt(data["start"]),
            end=_dt(data["end"]),
            segment_ids=tuple(data.get("segment_ids", [])),
            evidence=tuple(EvidenceItem.from_dict(item) for item in data.get("evidence", [])),
            values=tuple(_frac(value) for value in data.get("values", [])),
        )


@dataclass
class DeviceShiftReport:
    """单个设备在单个班次上的对账结果（透视的最小粒度）。"""

    shift: Shift
    device_id: str
    segments: list[Segment]
    observed_sources: list[str]
    confirmed_seconds: int = 0
    confirmed_integral: Fraction = field(default_factory=lambda: Fraction(0))
    conflict_seconds: int = 0
    stopped_seconds: int = 0
    uncovered_seconds: int = 0
    pending_conflicts: list[PendingInterval] = field(default_factory=list)
    stop_intervals: list[PendingInterval] = field(default_factory=list)
    uncovered_intervals: list[PendingInterval] = field(default_factory=list)

    @property
    def confirmed_average(self) -> Fraction | None:
        """已确认时间加权平均积压值；无确认覆盖时为 ``None``（不是 0）。"""
        if self.confirmed_seconds == 0:
            return None
        return self.confirmed_integral / Fraction(self.confirmed_seconds)

    @property
    def provable_hours(self) -> float:
        """可证工时：有已确认证据覆盖的时长（小时，浮点展示用）。"""
        return self.confirmed_seconds / 3600.0

    @property
    def provable_hours_exact(self) -> Fraction:
        return Fraction(self.confirmed_seconds, 3600)

    def pivot_dict(self, version_id: str = "") -> dict[str, Any]:
        average = self.confirmed_average
        return {
            "version_id": version_id,
            "granularity": "shift_device",
            "shift_id": self.shift.shift_id,
            "shift_name": self.shift.name,
            "shift_start": to_iso(self.shift.start),
            "shift_end": to_iso(self.shift.end),
            "shift_span_minutes": fraction_text(Fraction(self.shift.seconds, 60)),
            "device_id": self.device_id,
            "observed_sources": list(self.observed_sources),
            "confirmed_minutes": fraction_text(Fraction(self.confirmed_seconds, 60)),
            "provable_hours": round(self.provable_hours, 9),
            "provable_hours_exact": fraction_text(self.provable_hours_exact),
            "confirmed_average": float(average) if average is not None else None,
            "confirmed_average_exact": fraction_text(average),
            "confirmed_integral_value_minutes": fraction_text(self.confirmed_integral / 60),
            "conflict_minutes": fraction_text(Fraction(self.conflict_seconds, 60)),
            "conflict_interval_count": len(self.pending_conflicts),
            "stopped_minutes": fraction_text(Fraction(self.stopped_seconds, 60)),
            "uncovered_minutes": fraction_text(Fraction(self.uncovered_seconds, 60)),
            "segment_count": len(self.segments),
            "pending_conflicts": [item.to_dict() for item in self.pending_conflicts],
            "stop_intervals": [item.to_dict() for item in self.stop_intervals],
            "uncovered_intervals": [item.to_dict() for item in self.uncovered_intervals],
        }


@dataclass
class ShiftReport:
    """一个班次的汇总：含各设备明细与班次级透视。"""

    shift: Shift
    device_reports: dict[str, DeviceShiftReport]

    @property
    def devices(self) -> list[str]:
        return list(self.device_reports.keys())

    @property
    def segments(self) -> list[Segment]:
        result: list[Segment] = []
        for device_id in sorted(self.device_reports):
            result.extend(self.device_reports[device_id].segments)
        return result

    @property
    def observed_sources(self) -> list[str]:
        sources: set[str] = set()
        for report in self.device_reports.values():
            sources.update(report.observed_sources)
        return sorted(sources)

    @property
    def confirmed_seconds(self) -> int:
        return sum(report.confirmed_seconds for report in self.device_reports.values())

    @property
    def confirmed_integral(self) -> Fraction:
        return sum(
            (report.confirmed_integral for report in self.device_reports.values()),
            Fraction(0),
        )

    @property
    def confirmed_average(self) -> Fraction | None:
        if self.confirmed_seconds == 0:
            return None
        return self.confirmed_integral / Fraction(self.confirmed_seconds)

    @property
    def provable_hours(self) -> float:
        return self.confirmed_seconds / 3600.0

    @property
    def provable_hours_exact(self) -> Fraction:
        return Fraction(self.confirmed_seconds, 3600)

    @property
    def conflict_seconds(self) -> int:
        return sum(report.conflict_seconds for report in self.device_reports.values())

    @property
    def stopped_seconds(self) -> int:
        return sum(report.stopped_seconds for report in self.device_reports.values())

    @property
    def uncovered_seconds(self) -> int:
        return sum(report.uncovered_seconds for report in self.device_reports.values())

    @property
    def pending_conflicts(self) -> list[PendingInterval]:
        result: list[PendingInterval] = []
        for device_id in sorted(self.device_reports):
            result.extend(self.device_reports[device_id].pending_conflicts)
        return result

    @property
    def stop_intervals(self) -> list[PendingInterval]:
        result: list[PendingInterval] = []
        for device_id in sorted(self.device_reports):
            result.extend(self.device_reports[device_id].stop_intervals)
        return result

    @property
    def uncovered_intervals(self) -> list[PendingInterval]:
        result: list[PendingInterval] = []
        for device_id in sorted(self.device_reports):
            result.extend(self.device_reports[device_id].uncovered_intervals)
        return result

    def pivot_dict(self, version_id: str = "") -> dict[str, Any]:
        average = self.confirmed_average
        conflict_seconds = sum(r.conflict_seconds for r in self.device_reports.values())
        stopped_seconds = sum(r.stopped_seconds for r in self.device_reports.values())
        uncovered_seconds = sum(r.uncovered_seconds for r in self.device_reports.values())
        return {
            "version_id": version_id,
            "granularity": "shift",
            "shift_id": self.shift.shift_id,
            "shift_name": self.shift.name,
            "shift_start": to_iso(self.shift.start),
            "shift_end": to_iso(self.shift.end),
            "shift_span_minutes": fraction_text(Fraction(self.shift.seconds, 60)),
            "device_count": len(self.device_reports),
            "devices": sorted(self.device_reports),
            "observed_sources": self.observed_sources,
            "confirmed_minutes": fraction_text(Fraction(self.confirmed_seconds, 60)),
            "provable_hours": round(self.provable_hours, 9),
            "provable_hours_exact": fraction_text(Fraction(self.confirmed_seconds, 3600)),
            "confirmed_average": float(average) if average is not None else None,
            "confirmed_average_exact": fraction_text(average),
            "confirmed_integral_value_minutes": fraction_text(
                self.confirmed_integral / 60
            ),
            "conflict_minutes": fraction_text(Fraction(conflict_seconds, 60)),
            "conflict_interval_count": len(self.pending_conflicts),
            "stopped_minutes": fraction_text(Fraction(stopped_seconds, 60)),
            "uncovered_minutes": fraction_text(Fraction(uncovered_seconds, 60)),
            "segment_count": len(self.segments),
            "pending_conflicts": [item.to_dict() for item in self.pending_conflicts],
            "stop_intervals": [item.to_dict() for item in self.stop_intervals],
            "uncovered_intervals": [item.to_dict() for item in self.uncovered_intervals],
        }


@dataclass
class InputBundle:
    """一次对账的完整输入；版本快照逐字保存它，旧版据此对回自己的依据。"""

    shifts: list[Shift]
    sources: list[Source] = field(default_factory=list)
    readings: list[Reading] = field(default_factory=list)
    stops: list[StopInterval] = field(default_factory=list)
    confirmations: list[Confirmation] = field(default_factory=list)
    devices: list[str] | None = None
    bundle_id: str = ""

    def device_ids(self) -> list[str]:
        discovered = {
            reading.device_id for reading in self.readings
        } | {stop.device_id for stop in self.stops} | {
            confirmation.device_id for confirmation in self.confirmations
        }
        if self.devices:
            discovered.update(self.devices)
        return sorted(discovered)

    def source_ids(self) -> list[str]:
        declared = {source.source_id for source in self.sources}
        for collection in (self.readings, self.stops):
            declared.update(item.source_id for item in collection)
        for confirmation in self.confirmations:
            if confirmation.source_id:
                declared.add(confirmation.source_id)
        return sorted(declared)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "shifts": [shift.to_dict() for shift in self.shifts],
            "sources": [source.to_dict() for source in self.sources],
            "readings": [reading.to_dict() for reading in self.readings],
            "stops": [stop.to_dict() for stop in self.stops],
            "confirmations": [item.to_dict() for item in self.confirmations],
            "devices": self.devices,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InputBundle":
        return cls(
            shifts=[Shift.from_dict(item) for item in data.get("shifts", [])],
            sources=[Source.from_dict(item) for item in data.get("sources", [])],
            readings=[Reading.from_dict(item) for item in data.get("readings", [])],
            stops=[StopInterval.from_dict(item) for item in data.get("stops", [])],
            confirmations=[
                Confirmation.from_dict(item) for item in data.get("confirmations", [])
            ],
            devices=data.get("devices"),
            bundle_id=data.get("bundle_id", ""),
        )


@dataclass
class ReconciliationResult:
    """一次对账的完整结果（班次报告集合）。"""

    bundle: InputBundle
    shift_reports: dict[str, ShiftReport]
    generated_at: datetime

    @property
    def shifts(self) -> list[ShiftReport]:
        return [self.shift_reports[shift.shift_id] for shift in self.bundle.shifts]

    def all_segments(self) -> list[Segment]:
        segments: list[Segment] = []
        for report in self.shifts:
            segments.extend(report.segments)
        return segments

    def pending_conflicts(
        self, shift_id: str | None = None, device_id: str | None = None
    ) -> list[PendingInterval]:
        result: list[PendingInterval] = []
        for report in self.shifts:
            if shift_id is not None and report.shift.shift_id != shift_id:
                continue
            for interval in report.pending_conflicts:
                if device_id is None or interval.device_id == device_id:
                    result.append(interval)
        return result

    def pivot_rows(self, version_id: str = "") -> list[dict[str, Any]]:
        return [report.pivot_dict(version_id) for report in self.shifts]

    def device_pivot_rows(self, version_id: str = "") -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for report in self.shifts:
            for device_id in sorted(report.device_reports):
                rows.append(report.device_reports[device_id].pivot_dict(version_id))
        return rows

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": to_iso(self.generated_at),
            "shifts": [report.pivot_dict() for report in self.shifts],
            "device_reports": [
                report.pivot_dict() for report in self.device_pivot_rows()
            ],
            "segments": [segment.to_dict() for segment in self.all_segments()],
        }
