"""班次 Gauge 对账引擎。

算法要点（对应题目中的每条口径）：

1. **按真实时长加权，不按抓取行数平均**：所有证据端点（含班次边界）
   把班次切成原子时间片，每片时长以整数秒计；统计值为
   ``Σ(值 × 秒数) / Σ(确认秒数)``。采样密的站不会因为行多而放大峰值。
2. **停采不是零**：显式停采区间归类为 ``stopped``，只计入停采覆盖，
   不进入确认平均的分子或分母。
3. **同源同值的重复样本不重复计权**：同一原子片上多路证据值相同即
   合并为一条已确认值，时长只算一次；来源清单保留全部实际观测源。
4. **两源相冲 → 并列待核**：同一原子片上出现不同值（或值与停采冲突）
   时归类为 ``pending_conflict``，片上保留每一路的证据条目，可直接
   查到“哪两分钟、两路各是什么值、依据哪条签认”。
5. **跨班按真实归属切分**：证据区间先裁剪到每个班次 ``[start, end)``，
   跨班区间在边界处拆成两段，各自计入所属班次的合计。
6. **新确认只改对应窗**：确认只在其覆盖的原子片上形成裁决；引擎是纯
   函数，同一输入必得到同一结果，版本层据此保存不可变快照。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Any

from .model import (
    Confirmation,
    DeviceShiftReport,
    EvidenceItem,
    InputBundle,
    PendingInterval,
    Reading,
    ReconciliationResult,
    Segment,
    SegmentStatus,
    Shift,
    ShiftReport,
    StopInterval,
)
from .timeutil import duration_seconds


@dataclass(frozen=True)
class _Cover:
    """一条证据裁剪到某班次后的覆盖区间及其展示证据。"""

    kind: str
    ref_id: str
    source_id: str | None
    start: datetime
    end: datetime
    item: EvidenceItem
    value: Fraction | None = None


def _clip_to_shift(
    start: datetime, end: datetime, shift_start: datetime, shift_end: datetime
) -> tuple[datetime, datetime] | None:
    clipped_start = max(start, shift_start)
    clipped_end = min(end, shift_end)
    if clipped_end <= clipped_start:
        return None
    return clipped_start, clipped_end


def _reading_cover(reading: Reading, clip: tuple[datetime, datetime]) -> _Cover:
    start, end = clip
    item = EvidenceItem(
        kind="reading",
        ref_id=reading.reading_id,
        source_id=reading.source_id,
        start=start,
        end=end,
        value=reading.value,
        signed_at=reading.signed_at,
        note=reading.note,
    )
    return _Cover(
        kind="reading",
        ref_id=reading.reading_id,
        source_id=reading.source_id,
        start=start,
        end=end,
        item=item,
        value=reading.value,
    )


def _stop_cover(stop: StopInterval, clip: tuple[datetime, datetime]) -> _Cover:
    start, end = clip
    item = EvidenceItem(
        kind="stop",
        ref_id=stop.stop_id,
        source_id=stop.source_id,
        start=start,
        end=end,
        note=stop.reason,
        signed_at=stop.signed_at,
    )
    return _Cover(
        kind="stop",
        ref_id=stop.stop_id,
        source_id=stop.source_id,
        start=start,
        end=end,
        item=item,
    )


def _confirmation_cover(
    confirmation: Confirmation, clip: tuple[datetime, datetime]
) -> _Cover:
    start, end = clip
    item = EvidenceItem(
        kind="confirmation",
        ref_id=confirmation.confirmation_id,
        source_id=confirmation.source_id,
        start=start,
        end=end,
        value=confirmation.value,
        signed_at=confirmation.confirmed_at,
        note=confirmation.note,
    )
    return _Cover(
        kind="confirmation",
        ref_id=confirmation.confirmation_id,
        source_id=confirmation.source_id,
        start=start,
        end=end,
        item=item,
        value=confirmation.value,
    )


def _collect_covers(
    bundle: InputBundle, shift: Shift, device_id: str
) -> list[_Cover]:
    covers: list[_Cover] = []
    for reading in bundle.readings:
        if reading.device_id != device_id:
            continue
        clip = _clip_to_shift(reading.start, reading.end, shift.start, shift.end)
        if clip is not None:
            covers.append(_reading_cover(reading, clip))
    for stop in bundle.stops:
        if stop.device_id != device_id:
            continue
        clip = _clip_to_shift(stop.start, stop.end, shift.start, shift.end)
        if clip is not None:
            covers.append(_stop_cover(stop, clip))
    for confirmation in bundle.confirmations:
        if confirmation.device_id != device_id:
            continue
        clip = _clip_to_shift(
            confirmation.start, confirmation.end, shift.start, shift.end
        )
        if clip is not None:
            covers.append(_confirmation_cover(confirmation, clip))
    covers.sort(key=lambda cover: (cover.start, cover.end, cover.kind, cover.ref_id))
    return covers


def _classify_slice(
    t0: datetime, t1: datetime, covers: list[_Cover]
) -> tuple[SegmentStatus, Fraction | None, str | None, tuple[_Cover, ...]]:
    """返回 (状态, 有效取值, 裁决确认id, 片上全部证据覆盖)。"""
    covering = tuple(
        cover for cover in covers if cover.start <= t0 and cover.end >= t1
    )
    reading_covers = tuple(c for c in covering if c.kind == "reading")
    stop_covers = tuple(c for c in covering if c.kind == "stop")
    confirmation_covers = tuple(c for c in covering if c.kind == "confirmation")

    decided: list[tuple[str, Fraction]] = []
    for confirmation_cover in confirmation_covers:
        confirmation = confirmation_cover.item
        if confirmation.value is not None:
            decided.append((confirmation.ref_id, confirmation.value))
        elif confirmation.source_id is not None:
            endorsed = [
                cover.value
                for cover in reading_covers
                if cover.source_id == confirmation.source_id
                and cover.value is not None
            ]
            if len(set(endorsed)) == 1 and endorsed:
                decided.append((confirmation.ref_id, endorsed[0]))

    if decided:
        distinct_values = {value for _, value in decided}
        if len(distinct_values) == 1:
            return (
                SegmentStatus.CONFIRMED,
                decided[0][1],
                decided[0][0],
                covering,
            )
        return SegmentStatus.PENDING_CONFLICT, None, None, covering

    if not reading_covers and not stop_covers:
        return SegmentStatus.UNCOVERED, None, None, covering

    if reading_covers and stop_covers:
        return SegmentStatus.PENDING_CONFLICT, None, None, covering

    if reading_covers:
        distinct_values = {cover.value for cover in reading_covers}
        if len(distinct_values) == 1:
            return (
                SegmentStatus.CONFIRMED,
                next(iter(distinct_values)),
                None,
                covering,
            )
        return SegmentStatus.PENDING_CONFLICT, None, None, covering

    return SegmentStatus.STOPPED, None, None, covering


def _merge_runs(
    segments: list[Segment], kind: str
) -> list[PendingInterval]:
    intervals: list[PendingInterval] = []
    run: list[Segment] = []

    def flush(run_segments: list[Segment], index: int) -> None:
        if not run_segments:
            return
        first = run_segments[0]
        last = run_segments[-1]
        evidence_by_key: dict[tuple[str, str], EvidenceItem] = {}
        for segment in run_segments:
            for item in segment.evidence:
                evidence_by_key.setdefault((item.kind, item.ref_id), item)
        evidence = tuple(evidence_by_key.values())
        values = tuple(
            sorted(
                {
                    item.value
                    for item in evidence
                    if item.kind == "reading" and item.value is not None
                },
                key=lambda value: (value.numerator, value.denominator),
            )
        )
        interval_id = (
            f"{kind}-{first.shift_id}-{first.device_id}-{index:03d}"
        )
        intervals.append(
            PendingInterval(
                interval_id=interval_id,
                shift_id=first.shift_id,
                device_id=first.device_id,
                kind=kind,
                start=first.start,
                end=last.end,
                segment_ids=tuple(segment.segment_id for segment in run_segments),
                evidence=evidence,
                values=values,
            )
        )

    run_index = 0
    for segment in segments:
        segment_kind = _segment_kind(segment.status)
        if segment_kind == kind:
            if run and segment.start != run[-1].end:
                flush(run, run_index)
                run_index += 1
                run = []
            run.append(segment)
        else:
            if run:
                flush(run, run_index)
                run_index += 1
                run = []
    flush(run, run_index)
    return intervals


def _segment_kind(status: SegmentStatus) -> str | None:
    if status == SegmentStatus.PENDING_CONFLICT:
        return "conflict"
    if status == SegmentStatus.STOPPED:
        return "stopped"
    if status == SegmentStatus.UNCOVERED:
        return "uncovered"
    return None


class Reconciler:
    """无状态对账器；:meth:`reconcile` 是纯计算入口。"""

    def reconcile(
        self, bundle: InputBundle, generated_at: datetime | None = None
    ) -> ReconciliationResult:
        if not bundle.shifts:
            raise ValueError("InputBundle 至少需要一个班次")
        generated = generated_at or datetime.now()
        shift_reports: dict[str, Any] = {}
        for shift in bundle.shifts:
            shift_reports[shift.shift_id] = self._reconcile_shift(bundle, shift)
        return ReconciliationResult(
            bundle=bundle,
            shift_reports=shift_reports,
            generated_at=generated,
        )

    def _reconcile_shift(
        self, bundle: InputBundle, shift: Shift
    ) -> ShiftReport:
        device_reports: dict[str, DeviceShiftReport] = {}
        for device_id in bundle.device_ids():
            device_reports[device_id] = self._reconcile_device(bundle, shift, device_id)
        return ShiftReport(shift=shift, device_reports=device_reports)

    def _reconcile_device(
        self, bundle: InputBundle, shift: Shift, device_id: str
    ) -> DeviceShiftReport:
        covers = _collect_covers(bundle, shift, device_id)
        boundaries = {shift.start, shift.end}
        for cover in covers:
            boundaries.add(cover.start)
            boundaries.add(cover.end)
        timeline = sorted(boundaries)

        segments: list[Segment] = []
        confirmed_seconds = 0
        confirmed_integral = Fraction(0)
        conflict_seconds = 0
        stopped_seconds = 0
        uncovered_seconds = 0
        observed_sources: set[str] = set()

        for index in range(len(timeline) - 1):
            t0 = timeline[index]
            t1 = timeline[index + 1]
            seconds = duration_seconds(t0, t1)
            if seconds <= 0:
                continue
            status, value, resolved_by, covering = _classify_slice(t0, t1, covers)
            source_ids = tuple(
                sorted(
                    {
                        cover.source_id
                        for cover in covering
                        if cover.source_id is not None
                    }
                )
            )
            for cover in covering:
                if cover.source_id is not None:
                    observed_sources.add(cover.source_id)

            segment = Segment(
                segment_id=f"seg-{shift.shift_id}-{device_id}-{index:04d}",
                shift_id=shift.shift_id,
                device_id=device_id,
                start=t0,
                end=t1,
                status=status,
                value=value,
                source_ids=source_ids,
                evidence=tuple(cover.item for cover in covering),
                resolved_by=resolved_by,
            )
            segments.append(segment)

            if status == SegmentStatus.CONFIRMED and value is not None:
                confirmed_seconds += seconds
                confirmed_integral += value * seconds
            elif status == SegmentStatus.PENDING_CONFLICT:
                conflict_seconds += seconds
            elif status == SegmentStatus.STOPPED:
                stopped_seconds += seconds
            elif status == SegmentStatus.UNCOVERED:
                uncovered_seconds += seconds

        pending_conflicts = _merge_runs(segments, "conflict")
        stop_intervals = _merge_runs(segments, "stopped")
        uncovered_intervals = _merge_runs(segments, "uncovered")

        return DeviceShiftReport(
            shift=shift,
            device_id=device_id,
            segments=segments,
            observed_sources=sorted(observed_sources),
            confirmed_seconds=confirmed_seconds,
            confirmed_integral=confirmed_integral,
            conflict_seconds=conflict_seconds,
            stopped_seconds=stopped_seconds,
            uncovered_seconds=uncovered_seconds,
            pending_conflicts=pending_conflicts,
            stop_intervals=stop_intervals,
            uncovered_intervals=uncovered_intervals,
        )


def reconcile(bundle: InputBundle, generated_at: datetime | None = None) -> ReconciliationResult:
    """便捷函数：对完整输入束执行对账。"""
    return Reconciler().reconcile(bundle, generated_at=generated_at)


def canonical_stats(result: ReconciliationResult) -> dict[str, Any]:
    """提取可用于版本指纹与核对的班次级统计（精确分数转字符串）。"""
    return {
        "shifts": [
            {
                "shift_id": report.shift.shift_id,
                "start": report.shift.start.isoformat(),
                "end": report.shift.end.isoformat(),
                "observed_sources": report.observed_sources,
                "confirmed_seconds": report.confirmed_seconds,
                "confirmed_integral": str(report.confirmed_integral),
                "confirmed_average": (
                    str(report.confirmed_average)
                    if report.confirmed_average is not None
                    else None
                ),
                "conflict_seconds": sum(
                    item.seconds for item in report.pending_conflicts
                ),
                "stopped_seconds": sum(item.seconds for item in report.stop_intervals),
                "uncovered_seconds": sum(
                    item.seconds for item in report.uncovered_intervals
                ),
                "segment_count": len(report.segments),
                "conflict_intervals": [
                    {
                        "start": item.start.isoformat(),
                        "end": item.end.isoformat(),
                        "seconds": item.seconds,
                        "values": [str(v) for v in item.values],
                        "sources": sorted(
                            {
                                ev.source_id
                                for ev in item.evidence
                                if ev.source_id is not None
                            }
                        ),
                    }
                    for item in report.pending_conflicts
                ],
            }
            for report in result.shifts
        ]
    }
