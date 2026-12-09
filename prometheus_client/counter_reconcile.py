"""Evidence-based reconciliation for Prometheus Counter style observations.

The shipping daily report described in the task brief draws two kinds of
Counter artifacts as "zero speed":

* a process restart makes the counter drop (``110 -> 3``); the drop is a new
  process generation (``旧代`` / ``新代``), not negative or zero growth;
* a missing scrape leaves a long interval without samples (``8 -> 12`` over a
  longer gap); the raw delta of ``4`` is observed but continuity across the
  whole interval is not proven, so it stays pending until a valid
  same-generation backfill (``同代有效补档``) bridges the gap.

This module reconciles incoming observations (``来档``) by station (``站``)
and by true continuous intervals (``真实连续区间``). For every station it
reports:

* ``confirmed_growth`` -- actual growth inside continuously observed,
  same-generation segments (旧代 ``100->110`` gives 10; 新代 ``3->8`` gives 5);
* ``pending_growth`` -- raw deltas across long gaps whose continuity is
  unverified (the tail ``8->12`` gives 4, 待核);
* coverage time (``coverage_start`` / ``coverage_end`` and segment durations);
* gaps (``Gap`` records with duration and observed delta);
* effective zeros (``EffectiveZero``) -- genuinely flat pairs inside a
  continuous segment. Reset boundaries and long gaps are never counted as
  effective zeros.

Ingestion semantics:

* duplicate deliveries (``重复收件``) are idempotent via record id and content
  fingerprint and produce ``duplicate`` receipts;
* out-of-order arrivals (``先后不同的来档``) are reconciled from evidence
  timestamps by :func:`reconcile`, so arrival order does not change the result;
* receipts are stored independently of window lifecycle, so receipts for
  sealed windows (``已封窗口``) stay readable;
* sealing a window freezes the original daily report (``WindowSnapshot``); a
  later valid same-generation backfill creates a new ``WindowRevision`` that
  confirms the pending tail while the frozen report and independent lines are
  unchanged;
* :class:`StreamingReconciler` is a bounded-memory scroll reducer: a long
  chronological scroll (``长卷``) extending into already closed past time keeps
  only compact per-series segment/gap/zero state, so in-flight state does not
  grow with history.

The module depends only on the Python standard library.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import time
import uuid
from collections.abc import Mapping as MappingABC
from collections.abc import Sequence as SequenceABC
from dataclasses import asdict, dataclass, field
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

_NUMBER = Union[int, float]
_KEY = Tuple[str, Optional[str]]

_EPS = 1e-9

_READING_ALIASES = {
    "station": "station",
    "站": "station",
    "站点": "station",
    "station_id": "station",
    "line": "line",
    "产线": "line",
    "生产线": "line",
    "line_id": "line",
    "value": "value",
    "值": "value",
    "计数值": "value",
    "counter": "value",
    "timestamp": "timestamp",
    "time": "timestamp",
    "ts": "timestamp",
    "时间": "timestamp",
    "时间戳": "timestamp",
    "generation": "generation",
    "代": "generation",
    "世代": "generation",
    "generation_id": "generation",
    "epoch": "generation",
    "record_id": "record_id",
    "record": "record_id",
    "id": "record_id",
    "记录id": "record_id",
    "收件id": "record_id",
    "record_key": "record_id",
}


def format_number(value: _NUMBER) -> str:
    """Render integer-valued floats without a trailing ``.0``."""
    if isinstance(value, bool):
        return str(value)
    if value == int(value) and math.isfinite(value):
        return str(int(value))
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _stable_id(*parts: Any) -> str:
    return "::".join(str(part) for part in parts)


@dataclass(frozen=True)
class Reading:
    """One counter observation delivered to the daily report.

    ``timestamp`` is seconds since the Unix epoch (or any consistent time
    base); ``prometheus_client.samples.Timestamp`` objects are accepted via
    ``float()``.
    """

    station: str
    value: float
    timestamp: float
    line: Optional[str] = None
    generation: Optional[str] = None
    record_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.station, str) or not self.station.strip():
            raise ValueError("Reading.station must be a non-empty string")
        if not isinstance(self.value, (int, float)) or isinstance(self.value, bool):
            raise ValueError(f"Reading.value must be a number, got {self.value!r}")
        if not math.isfinite(float(self.value)):
            raise ValueError(f"Reading.value must be finite, got {self.value!r}")
        if not isinstance(self.timestamp, (int, float)) or isinstance(
            self.timestamp, bool
        ):
            raise ValueError(
                f"Reading.timestamp must be a number, got {self.timestamp!r}"
            )
        if not math.isfinite(float(self.timestamp)):
            raise ValueError(
                f"Reading.timestamp must be finite, got {self.timestamp!r}"
            )

    @staticmethod
    def coerce(obj: Union["Reading", MappingABC[str, Any], SequenceABC[Any]]) -> "Reading":
        """Build a :class:`Reading` from a Reading, mapping, or 3/4-tuple."""
        if isinstance(obj, Reading):
            return obj
        if isinstance(obj, MappingABC):
            mapped: Dict[str, Any] = {}
            for raw_key, raw_value in obj.items():
                key = _READING_ALIASES.get(str(raw_key).strip().lower())
                if key is None:
                    key = _READING_ALIASES.get(str(raw_key).strip())
                if key is not None and key not in mapped:
                    mapped[key] = raw_value
            missing = [
                name
                for name in ("station", "value", "timestamp")
                if name not in mapped
            ]
            if missing:
                raise ValueError(
                    "reading mapping is missing required fields: "
                    + ", ".join(missing)
                    + f" (got keys {list(obj.keys())!r})"
                )
            return Reading(
                station=str(mapped["station"]),
                value=float(mapped["value"]),
                timestamp=float(mapped["timestamp"]),
                line=None if mapped.get("line") is None else str(mapped["line"]),
                generation=None
                if mapped.get("generation") is None
                else str(mapped["generation"]),
                record_id=None
                if mapped.get("record_id") is None
                else str(mapped["record_id"]),
            )
        if isinstance(obj, SequenceABC) and not isinstance(obj, (str, bytes)):
            if len(obj) == 3:
                station, value, timestamp = obj
                return Reading(
                    station=str(station), value=float(value), timestamp=float(timestamp)
                )
            if len(obj) == 4:
                station, line, value, timestamp = obj
                return Reading(
                    station=str(station),
                    line=None if line is None else str(line),
                    value=float(value),
                    timestamp=float(timestamp),
                )
        raise TypeError(f"cannot coerce {obj!r} into a Reading")

    def fingerprint(self) -> Tuple[Any, ...]:
        return (
            self.station,
            self.line,
            self.generation,
            self.timestamp,
            self.value,
        )


@dataclass(frozen=True)
class ContinuityPolicy:
    """Rule deciding whether two consecutive same-generation samples are a
    continuous interval.

    A pair is continuous when ``0 <= dt <= max_gap`` (plus ``epsilon``). When
    ``max_gap`` is ``None`` it is inferred per chain from the smallest
    positive spacing observed in that chain multiplied by
    ``1 + tolerance_ratio``; a single missed scrape (2x the normal cadence)
    then becomes a gap while jitter around the fastest spacing stays
    continuous.
    """

    max_gap: Optional[float] = None
    tolerance_ratio: float = 0.25
    epsilon: float = _EPS

    def threshold(self, gaps: Sequence[float]) -> float:
        if self.max_gap is not None:
            return float(self.max_gap)
        positive = [gap for gap in gaps if gap is not None and gap > 0]
        if not positive:
            return math.inf
        return statistics.median(positive) * (1.0 + self.tolerance_ratio)


@dataclass(frozen=True)
class EffectiveZero:
    """An evidence-backed flat interval: the counter did not increase between
    two (or a run of) real samples inside a continuous segment."""

    station: str
    line: Optional[str]
    generation: str
    start_time: float
    end_time: float
    value: float
    pair_count: int = 1

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Gap:
    """A long interval between consecutive same-generation samples with no
    continuous evidence inside it (a missing scrape or an unusually long
    reporting interval)."""

    gap_id: str
    station: str
    line: Optional[str]
    generation: str
    start_time: float
    end_time: float
    start_value: float
    end_value: float
    observed_delta: float
    status: str = "pending"
    bridged: bool = False
    filling_record_ids: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ResetEvent:
    """A Counter process restart / generation boundary detected between two
    readings (explicit generation change and/or a value decrease)."""

    station: str
    line: Optional[str]
    at_time: float
    from_generation: Optional[str]
    to_generation: str
    from_value: float
    to_value: float
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Segment:
    """A maximal run of samples linked by continuous intervals within one
    generation."""

    segment_id: str
    station: str
    line: Optional[str]
    generation: str
    start_time: float
    end_time: float
    start_value: float
    end_value: float
    growth: float
    sample_count: int
    kind: str = "continuous"

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GenerationAccount:
    """Reconciled accounting for one process generation of one station line."""

    generation: str
    station: str
    line: Optional[str]
    sample_count: int
    start_time: Optional[float]
    end_time: Optional[float]
    segments: Tuple[Segment, ...]
    gaps: Tuple[Gap, ...]
    effective_zeros: Tuple[EffectiveZero, ...]
    reset: Optional[ResetEvent]
    confirmed_growth: float
    pending_growth: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generation": self.generation,
            "station": self.station,
            "line": self.line,
            "sample_count": self.sample_count,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "segments": [segment.to_dict() for segment in self.segments],
            "gaps": [gap.to_dict() for gap in self.gaps],
            "effective_zeros": [zero.to_dict() for zero in self.effective_zeros],
            "reset": self.reset.to_dict() if self.reset is not None else None,
            "confirmed_growth": self.confirmed_growth,
            "pending_growth": self.pending_growth,
        }


@dataclass(frozen=True)
class StationAccount:
    """Reconciled accounting for one station (and optional production line)."""

    station: str
    line: Optional[str]
    generations: Tuple[GenerationAccount, ...]
    reset_events: Tuple[ResetEvent, ...]
    gaps: Tuple[Gap, ...]
    effective_zeros: Tuple[EffectiveZero, ...]
    confirmed_growth: float
    pending_growth: float
    observed_growth: float
    coverage_start: Optional[float]
    coverage_end: Optional[float]
    covered_duration: float
    gap_duration: float
    reset_boundary_duration: float
    sample_count: int
    status: str

    def generation(self, generation: str) -> Optional[GenerationAccount]:
        for account in self.generations:
            if account.generation == generation:
                return account
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "station": self.station,
            "line": self.line,
            "generations": [gen.to_dict() for gen in self.generations],
            "reset_events": [event.to_dict() for event in self.reset_events],
            "gaps": [gap.to_dict() for gap in self.gaps],
            "effective_zeros": [zero.to_dict() for zero in self.effective_zeros],
            "confirmed_growth": self.confirmed_growth,
            "pending_growth": self.pending_growth,
            "observed_growth": self.observed_growth,
            "coverage_start": self.coverage_start,
            "coverage_end": self.coverage_end,
            "covered_duration": self.covered_duration,
            "gap_duration": self.gap_duration,
            "reset_boundary_duration": self.reset_boundary_duration,
            "sample_count": self.sample_count,
            "status": self.status,
        }


@dataclass(frozen=True)
class EvidenceConflict:
    station: str
    line: Optional[str]
    generation: Optional[str]
    timestamp: float
    values: Tuple[float, ...]
    record_ids: Tuple[Optional[str], ...]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReconciliationReport:
    """The full evidence-based reconciliation result."""

    stations: Tuple[StationAccount, ...]
    duplicate_records: int = 0
    duplicate_record_ids: Tuple[str, ...] = field(default_factory=tuple)
    conflicts: Tuple[EvidenceConflict, ...] = field(default_factory=tuple)
    policy: Dict[str, Any] = field(default_factory=dict)

    def station(
        self, station: str, line: Optional[str] = None
    ) -> Optional[StationAccount]:
        for account in self.stations:
            if account.station == station and (
                line is None or account.line == line
            ):
                return account
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stations": [station.to_dict() for station in self.stations],
            "duplicate_records": self.duplicate_records,
            "duplicate_record_ids": list(self.duplicate_record_ids),
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "policy": self.policy,
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def render_text(self) -> str:
        lines: List[str] = []
        lines.append("Counter reconciliation report")
        lines.append(
            f"stations={len(self.stations)} duplicates={self.duplicate_records} "
            f"conflicts={len(self.conflicts)}"
        )
        for station in self.stations:
            label = station.station if station.line is None else (
                f"{station.station}/{station.line}"
            )
            lines.append("")
            lines.append(
                f"[{label}] status={station.status} samples={station.sample_count} "
                f"confirmed_growth={format_number(station.confirmed_growth)} "
                f"pending_growth={format_number(station.pending_growth)} "
                f"observed_growth={format_number(station.observed_growth)}"
            )
            if station.coverage_start is not None and station.coverage_end is not None:
                lines.append(
                    f"  coverage: {format_number(station.coverage_start)}.."
                    f"{format_number(station.coverage_end)} "
                    f"(continuous={format_number(station.covered_duration)}s, "
                    f"gaps={format_number(station.gap_duration)}s, "
                    f"reset_boundaries={format_number(station.reset_boundary_duration)}s)"
                )
            for event in station.reset_events:
                lines.append(
                    f"  reset @{format_number(event.at_time)}: "
                    f"{format_number(event.from_value)} -> "
                    f"{format_number(event.to_value)} "
                    f"({event.from_generation} -> {event.to_generation}, {event.reason})"
                )
            for gen in station.generations:
                lines.append(
                    f"  generation={gen.generation} samples={gen.sample_count} "
                    f"confirmed={format_number(gen.confirmed_growth)} "
                    f"pending={format_number(gen.pending_growth)}"
                )
                for segment in gen.segments:
                    lines.append(
                        "    segment "
                        f"[{format_number(segment.start_time)}..{format_number(segment.end_time)}] "
                        f"values {format_number(segment.start_value)}->"
                        f"{format_number(segment.end_value)} growth="
                        f"{format_number(segment.growth)} samples={segment.sample_count} "
                        f"kind={segment.kind}"
                    )
                for gap in gen.gaps:
                    lines.append(
                        "    GAP "
                        f"[{format_number(gap.start_time)}..{format_number(gap.end_time)}] "
                        f"duration={format_number(gap.duration)}s "
                        f"values {format_number(gap.start_value)}->"
                        f"{format_number(gap.end_value)} "
                        f"observed_delta={format_number(gap.observed_delta)} "
                        f"status={gap.status}"
                    )
                for zero in gen.effective_zeros:
                    lines.append(
                        "    EFFECTIVE_ZERO "
                        f"[{format_number(zero.start_time)}..{format_number(zero.end_time)}] "
                        f"value={format_number(zero.value)} pairs={zero.pair_count}"
                    )
        return "\n".join(lines)


class ChainAccumulator:
    """Incremental accounting for one ordered same-generation chain.

    Feeding points in timestamp order keeps only the open segment builder and
    compact emitted records; memory use is proportional to exceptional
    intervals (gaps, zero runs, finished segments), not to the number of
    samples in one long continuous run.
    """

    def __init__(
        self,
        station: str,
        line: Optional[str],
        generation: str,
        policy: ContinuityPolicy,
    ) -> None:
        self.station = station
        self.line = line
        self.generation = generation
        self.policy = policy
        self._first: Optional[Reading] = None
        self._segment_start: Optional[Reading] = None
        self._previous: Optional[Reading] = None
        self._segment_sample_count = 0
        self._total_sample_count = 0
        self._min_positive_gap: Optional[float] = None
        self.segments: List[Segment] = []
        self.gaps: List[Gap] = []
        self.effective_zeros: List[EffectiveZero] = []
        self._zero_start: Optional[float] = None
        self._zero_end: Optional[float] = None
        self._zero_value: Optional[float] = None
        self._zero_pairs = 0
        self._finished_account: Optional[GenerationAccount] = None

    def add(self, reading: Reading) -> None:
        self._total_sample_count += 1
        if self._previous is None:
            self._first = reading
            self._segment_start = reading
            self._previous = reading
            self._segment_sample_count = 1
            return

        previous = self._previous
        delta_time = reading.timestamp - previous.timestamp
        if delta_time > 0:
            if self._min_positive_gap is None or delta_time < self._min_positive_gap:
                self._min_positive_gap = delta_time
        threshold = self.policy.threshold(
            [self._min_positive_gap] if self._min_positive_gap is not None else []
        )
        continuous = (
            delta_time >= -self.policy.epsilon
            and delta_time <= threshold + self.policy.epsilon
            and reading.value >= previous.value - self.policy.epsilon
        )

        if continuous:
            self._segment_sample_count += 1
            if reading.value == previous.value:
                self._extend_zero_run(previous.timestamp, reading.timestamp, previous.value)
            else:
                self._close_zero_run()
            self._previous = reading
            return

        self._close_zero_run()
        self._emit_segment(self._segment_start, previous, self._segment_sample_count)
        gap_id = _stable_id(
            self.station,
            self.line or "",
            self.generation,
            "gap",
            previous.timestamp,
            reading.timestamp,
        )
        self.gaps.append(
            Gap(
                gap_id=gap_id,
                station=self.station,
                line=self.line,
                generation=self.generation,
                start_time=previous.timestamp,
                end_time=reading.timestamp,
                start_value=previous.value,
                end_value=reading.value,
                observed_delta=reading.value - previous.value,
            )
        )
        self._segment_start = reading
        self._previous = reading
        self._segment_sample_count = 1

    def _extend_zero_run(
        self, start_time: float, end_time: float, value: float
    ) -> None:
        if self._zero_start is None:
            self._zero_start = start_time
            self._zero_end = end_time
            self._zero_value = value
            self._zero_pairs = 1
        else:
            self._zero_end = end_time
            self._zero_pairs += 1

    def _close_zero_run(self) -> None:
        if self._zero_start is not None and self._zero_value is not None:
            self.effective_zeros.append(
                EffectiveZero(
                    station=self.station,
                    line=self.line,
                    generation=self.generation,
                    start_time=self._zero_start,
                    end_time=self._zero_end if self._zero_end is not None else self._zero_start,
                    value=self._zero_value,
                    pair_count=self._zero_pairs,
                )
            )
        self._zero_start = None
        self._zero_end = None
        self._zero_value = None
        self._zero_pairs = 0

    def _emit_segment(
        self, start: Optional[Reading], end: Reading, sample_count: int
    ) -> None:
        if start is None:
            return
        segment_id = _stable_id(
            self.station,
            self.line or "",
            self.generation,
            "segment",
            start.timestamp,
            end.timestamp,
        )
        kind = "point" if sample_count <= 1 else "continuous"
        self.segments.append(
            Segment(
                segment_id=segment_id,
                station=self.station,
                line=self.line,
                generation=self.generation,
                start_time=start.timestamp,
                end_time=end.timestamp,
                start_value=start.value,
                end_value=end.value,
                growth=end.value - start.value,
                sample_count=sample_count,
                kind=kind,
            )
        )

    def finish(self, reset: Optional[ResetEvent] = None) -> GenerationAccount:
        if self._finished_account is not None:
            return self._finished_account
        self._close_zero_run()
        if self._previous is not None:
            self._emit_segment(
                self._segment_start, self._previous, self._segment_sample_count
            )
        confirmed = sum(segment.growth for segment in self.segments)
        pending = sum(gap.observed_delta for gap in self.gaps)
        account = GenerationAccount(
            generation=self.generation,
            station=self.station,
            line=self.line,
            sample_count=self._total_sample_count,
            start_time=self._first.timestamp if self._first is not None else None,
            end_time=self._previous.timestamp if self._previous is not None else None,
            segments=tuple(self.segments),
            gaps=tuple(self.gaps),
            effective_zeros=tuple(self.effective_zeros),
            reset=reset,
            confirmed_growth=confirmed,
            pending_growth=pending,
        )
        self._finished_account = account
        return account


def _make_reset_event(
    station: str,
    line: Optional[str],
    at_time: float,
    from_generation: Optional[str],
    to_generation: str,
    from_value: float,
    to_value: float,
    reasons: Sequence[str],
) -> ResetEvent:
    return ResetEvent(
        station=station,
        line=line,
        at_time=at_time,
        from_generation=from_generation,
        to_generation=to_generation,
        from_value=from_value,
        to_value=to_value,
        reason="+".join(reasons) or "generation_boundary",
    )


def _collect_reset_events(points: Sequence[Reading]) -> List[ResetEvent]:
    """Chronological scan over the evidence for restart / epoch boundaries.

    Adjacent evidence points in timestamp order bound a reset when the
    generation label changes or the counter value decreases. This scan is
    independent of arrival order because ``points`` is time-sorted.
    """
    events: List[ResetEvent] = []
    for previous, current in zip(points, points[1:]):
        label_change = (
            previous.generation is not None
            and current.generation is not None
            and current.generation != previous.generation
        )
        decrease = current.value < previous.value - _EPS
        if label_change or decrease:
            reasons: List[str] = []
            if label_change:
                reasons.append("explicit_generation")
            if decrease:
                reasons.append("counter_decrease")
            events.append(
                _make_reset_event(
                    current.station,
                    current.line,
                    current.timestamp,
                    previous.generation,
                    current.generation or "generation",
                    previous.value,
                    current.value,
                    reasons,
                )
            )
    return events


def _split_generations(
    points: Sequence[Reading],
) -> List[Tuple[str, List[Reading], Optional[ResetEvent]]]:
    """Partition time-sorted readings into same-generation accounting chains.

    Explicit generation labels (旧代/新代) are generation identities: readings
    sharing a label form one chain even if a record of another generation
    arrives interleaved or late. A value decrease inside one labeled epoch
    starts a reset sub-chain. Readings without labels are split purely by
    Counter decreases in chronological order.
    """
    labeled: Dict[str, List[Reading]] = {}
    label_first_time: Dict[str, float] = {}
    unlabeled: List[Reading] = []
    for reading in points:
        if reading.generation is None:
            unlabeled.append(reading)
        else:
            labeled.setdefault(reading.generation, []).append(reading)
            label_first_time.setdefault(reading.generation, reading.timestamp)

    chains: List[Tuple[str, List[Reading], Optional[ResetEvent]]] = []

    for label in sorted(labeled, key=lambda name: label_first_time[name]):
        group = labeled[label]
        sub_index = 0
        current_points: List[Reading] = []
        previous: Optional[Reading] = None
        for reading in group:
            if previous is not None and reading.value < previous.value - _EPS:
                chain_label = label if sub_index == 0 else f"{label}#reset-{sub_index}"
                reset = _make_reset_event(
                    reading.station,
                    reading.line,
                    reading.timestamp,
                    chain_label,
                    f"{label}#reset-{sub_index + 1}",
                    previous.value,
                    reading.value,
                    ["counter_decrease"],
                )
                chains.append((chain_label, current_points, reset))
                sub_index += 1
                current_points = [reading]
            else:
                current_points.append(reading)
            previous = reading
        if current_points:
            chain_label = label if sub_index == 0 else f"{label}#reset-{sub_index}"
            chains.append((chain_label, current_points, None))

    chain_index = 0
    current_label: Optional[str] = None
    current_points: List[Reading] = []
    for reading in unlabeled:
        if not current_points:
            chain_index += 1
            current_label = f"generation-{chain_index}"
            current_points = [reading]
            continue
        previous = current_points[-1]
        if reading.value < previous.value - _EPS:
            chains.append((current_label or f"generation-{chain_index}", current_points, None))
            chain_index += 1
            current_label = f"generation-{chain_index}"
            current_points = [reading]
        else:
            current_points.append(reading)
    if current_points:
        chains.append((current_label or f"generation-{chain_index}", current_points, None))

    chains.sort(key=lambda chain: chain[1][0].timestamp)
    return chains


def _assemble_station(
    station: str,
    line: Optional[str],
    series_points: Sequence[Reading],
    policy: ContinuityPolicy,
) -> StationAccount:
    ordered = sorted(series_points, key=lambda r: (r.timestamp, r.record_id or "", r.value))

    collapsed: List[Reading] = []
    index = 0
    while index < len(ordered):
        group = [ordered[index]]
        index += 1
        while index < len(ordered) and ordered[index].timestamp == group[0].timestamp:
            group.append(ordered[index])
            index += 1
        collapsed.append(group[0])

    generation_accounts: List[GenerationAccount] = []
    reset_events = _collect_reset_events(collapsed)
    seen_reset_keys = {
        (event.at_time, event.from_value, event.to_value, event.reason)
        for event in reset_events
    }
    for label, chain_points, chain_reset in _split_generations(collapsed):
        if policy.max_gap is None:
            chain_gaps = [
                chain_points[position + 1].timestamp - chain_points[position].timestamp
                for position in range(len(chain_points) - 1)
            ]
            chain_policy = ContinuityPolicy(
                max_gap=policy.threshold(chain_gaps),
                tolerance_ratio=policy.tolerance_ratio,
                epsilon=policy.epsilon,
            )
        else:
            chain_policy = policy
        accumulator = ChainAccumulator(station, line, label, chain_policy)
        for reading in chain_points:
            accumulator.add(reading)
        generation_accounts.append(accumulator.finish(reset=chain_reset))
        if chain_reset is not None:
            reset_key = (
                chain_reset.at_time,
                chain_reset.from_value,
                chain_reset.to_value,
                chain_reset.reason,
            )
            if reset_key not in seen_reset_keys:
                seen_reset_keys.add(reset_key)
                reset_events.append(chain_reset)
    reset_events.sort(key=lambda event: event.at_time)

    gaps = tuple(gap for gen in generation_accounts for gap in gen.gaps)
    zeros = tuple(zero for gen in generation_accounts for zero in gen.effective_zeros)
    confirmed = sum(gen.confirmed_growth for gen in generation_accounts)
    pending = sum(gen.pending_growth for gen in generation_accounts)
    timestamps = [reading.timestamp for reading in collapsed]
    covered_duration = sum(segment.duration for gen in generation_accounts for segment in gen.segments)
    gap_duration = sum(gap.duration for gap in gaps)
    reset_duration = 0.0
    for event in reset_events:
        previous_time = None
        for reading in collapsed:
            if reading.timestamp < event.at_time:
                previous_time = reading.timestamp
        if previous_time is not None:
            reset_duration += event.at_time - previous_time

    status = "verified" if pending <= _EPS else "pending"
    return StationAccount(
        station=station,
        line=line,
        generations=tuple(generation_accounts),
        reset_events=tuple(reset_events),
        gaps=gaps,
        effective_zeros=zeros,
        confirmed_growth=confirmed,
        pending_growth=pending,
        observed_growth=confirmed + pending,
        coverage_start=min(timestamps) if timestamps else None,
        coverage_end=max(timestamps) if timestamps else None,
        covered_duration=covered_duration,
        gap_duration=gap_duration,
        reset_boundary_duration=max(reset_duration, 0.0),
        sample_count=len(collapsed),
        status=status,
    )


def reconcile(
    records: Iterable[Union[Reading, MappingABC[str, Any], Sequence[Any]]],
    policy: Optional[ContinuityPolicy] = None,
) -> ReconciliationReport:
    """Reconcile an evidence set into per-station continuous-interval accounts.

    Arrival order is irrelevant: readings are deduplicated and ordered by
    evidence timestamp. Duplicate deliveries (same record id or identical
    content) are counted once.
    """
    effective_policy = policy or ContinuityPolicy()

    unique_readings: List[Reading] = []
    duplicate_count = 0
    duplicate_record_ids: List[str] = []
    seen_fingerprints: set = set()
    seen_record_ids: set = set()

    for raw in records:
        reading = Reading.coerce(raw)
        is_duplicate = False
        if reading.record_id is not None:
            if reading.record_id in seen_record_ids:
                is_duplicate = True
                duplicate_record_ids.append(reading.record_id)
            else:
                seen_record_ids.add(reading.record_id)
        fingerprint = reading.fingerprint()
        if fingerprint in seen_fingerprints:
            is_duplicate = True
        else:
            seen_fingerprints.add(fingerprint)
        if is_duplicate:
            duplicate_count += 1
            continue
        unique_readings.append(reading)

    order: List[_KEY] = []
    grouped: Dict[_KEY, List[Reading]] = {}
    for reading in unique_readings:
        key = (reading.station, reading.line)
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(reading)

    stations: List[StationAccount] = []
    conflicts: List[EvidenceConflict] = []
    for key in order:
        station, line = key
        account = _assemble_station(station, line, grouped[key], effective_policy)
        stations.append(account)
        conflicts.extend(_collect_conflicts(grouped[key]))

    return ReconciliationReport(
        stations=tuple(stations),
        duplicate_records=duplicate_count,
        duplicate_record_ids=tuple(duplicate_record_ids),
        conflicts=tuple(conflicts),
        policy={
            "max_gap": effective_policy.max_gap,
            "tolerance_ratio": effective_policy.tolerance_ratio,
        },
    )


def _collect_conflicts(series_points: Sequence[Reading]) -> List[EvidenceConflict]:
    ordered = sorted(
        series_points, key=lambda r: (r.timestamp, r.record_id or "", r.value)
    )
    conflicts: List[EvidenceConflict] = []
    index = 0
    while index < len(ordered):
        group = [ordered[index]]
        index += 1
        while index < len(ordered) and ordered[index].timestamp == group[0].timestamp:
            group.append(ordered[index])
            index += 1
        distinct_values = tuple(sorted({reading.value for reading in group}))
        if len(distinct_values) > 1:
            conflicts.append(
                EvidenceConflict(
                    station=group[0].station,
                    line=group[0].line,
                    generation=group[0].generation,
                    timestamp=group[0].timestamp,
                    values=distinct_values,
                    record_ids=tuple(reading.record_id for reading in group),
                )
            )
    return conflicts


class _StreamingSeries:
    """Per-series incremental state for :class:`StreamingReconciler`."""

    def __init__(
        self, station: str, line: Optional[str], policy: ContinuityPolicy
    ) -> None:
        self.station = station
        self.line = line
        self.policy = policy
        self.current: Optional[ChainAccumulator] = None
        self.chains: List[ChainAccumulator] = []
        self.reset_events: List[ResetEvent] = []
        self.generation_number = 0
        self.last_added: Optional[Reading] = None
        self.duplicate_count = 0

    def add(self, reading: Reading) -> None:
        if self.last_added is not None and (
            reading.timestamp == self.last_added.timestamp
            and reading.value == self.last_added.value
            and reading.generation == self.last_added.generation
        ):
            self.duplicate_count += 1
            return
        self.last_added = reading

        if self.current is None:
            self.generation_number += 1
            label = reading.generation or f"generation-{self.generation_number}"
            self.current = ChainAccumulator(
                self.station, self.line, label, self.policy
            )
            self.current.add(reading)
            return

        previous = self.current._previous
        assert previous is not None
        label_change = (
            reading.generation is not None
            and reading.generation != self.current.generation
        )
        decrease = reading.value < previous.value - self.policy.epsilon
        if label_change or decrease:
            finished_generation = self.current.generation
            self.chains.append(self.current)
            reason_parts = []
            if label_change:
                reason_parts.append("explicit_generation")
            if decrease:
                reason_parts.append("counter_decrease")
            self.reset_events.append(
                ResetEvent(
                    station=self.station,
                    line=self.line,
                    at_time=reading.timestamp,
                    from_generation=finished_generation,
                    to_generation=reading.generation
                    or f"generation-{self.generation_number + 1}",
                    from_value=previous.value,
                    to_value=reading.value,
                    reason="+".join(reason_parts) or "generation_boundary",
                )
            )
            self.generation_number += 1
            label = reading.generation or f"generation-{self.generation_number}"
            self.current = ChainAccumulator(
                self.station, self.line, label, self.policy
            )
        self.current.add(reading)

    def account(self) -> StationAccount:
        if self.current is not None:
            self.chains.append(self.current)
            self.current = None
        generation_accounts = [chain.finish() for chain in self.chains]
        gaps = tuple(gap for gen in generation_accounts for gap in gen.gaps)
        zeros = tuple(zero for gen in generation_accounts for zero in gen.effective_zeros)
        confirmed = sum(gen.confirmed_growth for gen in generation_accounts)
        pending = sum(gen.pending_growth for gen in generation_accounts)
        timestamps = [
            reading.timestamp
            for chain in self.chains
            for reading in [chain._first, chain._previous]
            if reading is not None
        ]
        covered_duration = sum(
            segment.duration for gen in generation_accounts for segment in gen.segments
        )
        gap_duration = sum(gap.duration for gap in gaps)
        sample_count = sum(gen.sample_count for gen in generation_accounts)
        status = "verified" if pending <= self.policy.epsilon else "pending"
        return StationAccount(
            station=self.station,
            line=self.line,
            generations=tuple(generation_accounts),
            reset_events=tuple(self.reset_events),
            gaps=gaps,
            effective_zeros=zeros,
            confirmed_growth=confirmed,
            pending_growth=pending,
            observed_growth=confirmed + pending,
            coverage_start=min(timestamps) if timestamps else None,
            coverage_end=max(timestamps) if timestamps else None,
            covered_duration=covered_duration,
            gap_duration=gap_duration,
            reset_boundary_duration=0.0,
            sample_count=sample_count,
            status=status,
        )

    def retained_record_count(self) -> int:
        chains = list(self.chains)
        if self.current is not None:
            chains.append(self.current)
        return sum(
            len(chain.segments) + len(chain.gaps) + len(chain.effective_zeros)
            for chain in chains
        )


class StreamingReconciler:
    """Single-pass, bounded-memory reconciler for a chronological scroll.

    Unlike :func:`reconcile` this never sorts or retains the full evidence
    set: each series keeps compact chain builders and emitted interval records.
    It is intended for long append-only scrolls (``长卷``) whose timestamps may
    reach far into already closed past windows; live state stays proportional
    to series and exceptional intervals, not to total history length.
    """

    def __init__(self, policy: Optional[ContinuityPolicy] = None) -> None:
        self.policy = policy or ContinuityPolicy()
        self._series: Dict[_KEY, _StreamingSeries] = {}
        self.duplicate_records = 0

    def add(self, record: Union[Reading, MappingABC[str, Any], Sequence[Any]]) -> "StreamingReconciler":
        reading = Reading.coerce(record)
        key = (reading.station, reading.line)
        series = self._series.get(key)
        if series is None:
            series = _StreamingSeries(reading.station, reading.line, self.policy)
            self._series[key] = series
        before = series.duplicate_count
        series.add(reading)
        self.duplicate_records += series.duplicate_count - before
        return self

    def feed(
        self, records: Iterable[Union[Reading, MappingABC[str, Any], Sequence[Any]]]
    ) -> "StreamingReconciler":
        for record in records:
            self.add(record)
        return self

    def report(self) -> ReconciliationReport:
        stations = tuple(series.account() for series in self._series.values())
        return ReconciliationReport(
            stations=stations,
            duplicate_records=self.duplicate_records,
            policy={
                "max_gap": self.policy.max_gap,
                "tolerance_ratio": self.policy.tolerance_ratio,
                "mode": "streaming",
            },
        )

    def retained_record_count(self) -> int:
        return sum(series.retained_record_count() for series in self._series.values())


def stream_reconcile(
    records: Iterable[Union[Reading, MappingABC[str, Any], Sequence[Any]]],
    policy: Optional[ContinuityPolicy] = None,
) -> ReconciliationReport:
    """Consume a chronological record stream with bounded compact state."""
    return StreamingReconciler(policy).feed(records).report()


@dataclass(frozen=True)
class RecordReceipt:
    record_id: str
    status: str
    window_id: str
    detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class IngestReceipt:
    receipt_id: str
    batch_id: str
    created_at: float
    window_ids: Tuple[str, ...]
    received: int
    accepted: int
    duplicates: int
    rejected: int
    late_backfills: int
    items: Tuple[RecordReceipt, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "batch_id": self.batch_id,
            "created_at": self.created_at,
            "window_ids": list(self.window_ids),
            "received": self.received,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "late_backfills": self.late_backfills,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class WindowSnapshot:
    """Immutable frozen daily report for a sealed window (the 原日报)."""

    window_id: str
    sealed_at: float
    report: ReconciliationReport
    batch_ids: Tuple[str, ...]
    version: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_id": self.window_id,
            "sealed_at": self.sealed_at,
            "version": self.version,
            "batch_ids": list(self.batch_ids),
            "report": self.report.to_dict(),
        }


@dataclass(frozen=True)
class ResolvedGap:
    station: str
    line: Optional[str]
    generation: str
    start_time: float
    end_time: float
    confirmed_delta: float
    filling_record_ids: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WindowRevision:
    """A new reconciliation version produced by valid late evidence."""

    window_id: str
    version: int
    created_at: float
    batch_id: str
    report: ReconciliationReport
    resolved_gaps: Tuple[ResolvedGap, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_id": self.window_id,
            "version": self.version,
            "created_at": self.created_at,
            "batch_id": self.batch_id,
            "resolved_gaps": [gap.to_dict() for gap in self.resolved_gaps],
            "report": self.report.to_dict(),
        }


class _WindowState:
    __slots__ = (
        "window_id",
        "readings",
        "batch_ids",
        "sealed",
        "snapshot",
        "revisions",
    )

    def __init__(self, window_id: str) -> None:
        self.window_id = window_id
        self.readings: List[Reading] = []
        self.batch_ids: List[str] = []
        self.sealed = False
        self.snapshot: Optional[WindowSnapshot] = None
        self.revisions: List[WindowRevision] = []


class DailyReportLedger:
    """Ingestion ledger with receipts, daily windows, sealing and revisions.

    Receipts are retained in a registry independent of window sealing, so a
    receipt for an already sealed window remains readable immediately and
    indefinitely. Sealing freezes a :class:`WindowSnapshot`; accepted records
    arriving afterwards create a :class:`WindowRevision` (the new version)
    without mutating the frozen snapshot.
    """

    def __init__(
        self,
        policy: Optional[ContinuityPolicy] = None,
        window_seconds: float = 86400.0,
        clock: Optional[Any] = None,
    ) -> None:
        self.policy = policy or ContinuityPolicy()
        self.window_seconds = float(window_seconds)
        self._clock = clock or time.time
        self._receipts: Dict[str, IngestReceipt] = {}
        self._window_batches: Dict[str, List[str]] = {}
        self._windows: Dict[str, _WindowState] = {}
        self._seen_record_ids: Dict[str, str] = {}
        self._seen_fingerprints: set = set()
        self._batch_sequence = 0
        self._receipt_sequence = 0

    def window_id_for(self, timestamp: float) -> str:
        return str(int(float(timestamp) // self.window_seconds))

    def window_ids(self) -> Tuple[str, ...]:
        return tuple(self._windows.keys())

    def get_receipt(self, batch_id: str) -> IngestReceipt:
        return self._receipts[batch_id]

    def receipts_for_window(self, window_id: str) -> Tuple[IngestReceipt, ...]:
        return tuple(
            self._receipts[batch_id]
            for batch_id in self._window_batches.get(window_id, [])
            if batch_id in self._receipts
        )

    def snapshot(self, window_id: str) -> WindowSnapshot:
        window = self._windows[window_id]
        if window.snapshot is None:
            raise ValueError(f"window {window_id!r} is not sealed")
        return window.snapshot

    def latest_revision(self, window_id: str) -> Optional[WindowRevision]:
        window = self._windows[window_id]
        return window.revisions[-1] if window.revisions else None

    def is_sealed(self, window_id: str) -> bool:
        return self._windows.get(window_id).sealed if window_id in self._windows else False

    def current_report(self, window_id: str) -> ReconciliationReport:
        window = self._windows[window_id]
        if window.revisions:
            return window.revisions[-1].report
        if window.snapshot is not None:
            return window.snapshot.report
        return reconcile(window.readings, self.policy)

    def report(
        self,
        window_id: Optional[str] = None,
    ) -> ReconciliationReport:
        if window_id is not None:
            return self.current_report(window_id)
        all_readings: List[Reading] = []
        for window in self._windows.values():
            all_readings.extend(window.readings)
        return reconcile(all_readings, self.policy)

    def ingest(
        self,
        records: Iterable[Union[Reading, MappingABC[str, Any], Sequence[Any]]],
        batch_id: Optional[str] = None,
    ) -> IngestReceipt:
        self._batch_sequence += 1
        batch_id = batch_id or f"batch-{self._batch_sequence:06d}"
        if batch_id in self._receipts:
            raise ValueError(f"batch_id {batch_id!r} already has a receipt")
        self._receipt_sequence += 1
        receipt_id = f"receipt-{self._receipt_sequence:06d}-{uuid.uuid4().hex[:8]}"
        created_at = float(self._clock())

        items: List[RecordReceipt] = []
        touched_windows: Dict[str, bool] = {}
        target_windows: Dict[str, bool] = {}
        received = accepted = duplicates = rejected = late = 0

        for raw in records:
            received += 1
            try:
                reading = Reading.coerce(raw)
            except (TypeError, ValueError) as exc:
                rejected += 1
                items.append(
                    RecordReceipt(
                        record_id=f"invalid-{received}",
                        status="rejected",
                        window_id="",
                        detail=str(exc),
                    )
                )
                continue

            window_id = self.window_id_for(reading.timestamp)
            window = self._windows.get(window_id)
            already_sealed = window is not None and window.sealed
            target_windows[window_id] = already_sealed
            if batch_id not in self._window_batches.setdefault(window_id, []):
                self._window_batches[window_id].append(batch_id)

            duplicate_reason: Optional[str] = None
            if reading.record_id is not None:
                prior_batch = self._seen_record_ids.get(reading.record_id)
                if prior_batch is not None:
                    duplicate_reason = (
                        f"record_id {reading.record_id!r} already received in {prior_batch}"
                    )
            fingerprint = reading.fingerprint()
            if duplicate_reason is None and fingerprint in self._seen_fingerprints:
                duplicate_reason = "identical observation content already received"

            if duplicate_reason is not None:
                duplicates += 1
                items.append(
                    RecordReceipt(
                        record_id=reading.record_id or f"dup-{received}",
                        status="duplicate",
                        window_id=window_id,
                        detail=duplicate_reason,
                    )
                )
                continue

            if reading.record_id is not None:
                self._seen_record_ids[reading.record_id] = batch_id
            self._seen_fingerprints.add(fingerprint)

            if window is None:
                window = _WindowState(window_id)
                self._windows[window_id] = window
            window.readings.append(reading)
            if batch_id not in window.batch_ids:
                window.batch_ids.append(batch_id)
            touched_windows[window_id] = already_sealed

            accepted += 1
            if already_sealed:
                late += 1
                status = "late_backfill"
            else:
                status = "accepted"
            items.append(
                RecordReceipt(
                    record_id=reading.record_id or f"reading-{received}",
                    status=status,
                    window_id=window_id,
                )
            )

        receipt = IngestReceipt(
            receipt_id=receipt_id,
            batch_id=batch_id,
            created_at=created_at,
            window_ids=tuple(sorted(target_windows)),
            received=received,
            accepted=accepted,
            duplicates=duplicates,
            rejected=rejected,
            late_backfills=late,
            items=tuple(items),
        )
        self._receipts[batch_id] = receipt

        for window_id, was_sealed in touched_windows.items():
            if was_sealed and self._windows[window_id].sealed:
                self._create_revision(window_id, batch_id)

        return receipt

    def seal_window(self, window_id: str) -> WindowSnapshot:
        window = self._windows[window_id]
        if window.snapshot is not None:
            return window.snapshot
        report = reconcile(window.readings, self.policy)
        snapshot = WindowSnapshot(
            window_id=window_id,
            sealed_at=float(self._clock()),
            report=report,
            batch_ids=tuple(window.batch_ids),
            version=0,
        )
        window.sealed = True
        window.snapshot = snapshot
        return snapshot

    def seal_all(self) -> Tuple[WindowSnapshot, ...]:
        return tuple(
            self.seal_window(window_id)
            for window_id in list(self._windows.keys())
        )

    def _create_revision(self, window_id: str, batch_id: str) -> WindowRevision:
        window = self._windows[window_id]
        previous_report = (
            window.revisions[-1].report
            if window.revisions
            else window.snapshot.report
            if window.snapshot is not None
            else None
        )
        new_report = reconcile(window.readings, self.policy)
        resolved = self._find_resolved_gaps(window, previous_report, new_report)
        revision = WindowRevision(
            window_id=window_id,
            version=len(window.revisions) + 1,
            created_at=float(self._clock()),
            batch_id=batch_id,
            report=new_report,
            resolved_gaps=tuple(resolved),
        )
        window.revisions.append(revision)
        return revision

    @staticmethod
    def _find_resolved_gaps(
        window: _WindowState,
        previous_report: Optional[ReconciliationReport],
        new_report: ReconciliationReport,
    ) -> List[ResolvedGap]:
        if previous_report is None:
            return []
        resolved: List[ResolvedGap] = []
        for old_station in previous_report.stations:
            new_station = new_report.station(old_station.station, old_station.line)
            if new_station is None:
                continue
            for gap in old_station.gaps:
                new_generation = new_station.generation(gap.generation)
                if new_generation is None:
                    continue
                covered = any(
                    segment.kind == "continuous"
                    and segment.start_time <= gap.start_time + _EPS
                    and segment.end_time >= gap.end_time - _EPS
                    for segment in new_generation.segments
                )
                if not covered:
                    continue
                filling_ids = tuple(
                    reading.record_id
                    for reading in window.readings
                    if reading.station == gap.station
                    and reading.line == gap.line
                    and reading.generation == gap.generation
                    and gap.start_time < reading.timestamp < gap.end_time
                    and reading.record_id is not None
                )
                resolved.append(
                    ResolvedGap(
                        station=gap.station,
                        line=gap.line,
                        generation=gap.generation,
                        start_time=gap.start_time,
                        end_time=gap.end_time,
                        confirmed_delta=gap.observed_delta,
                        filling_record_ids=filling_ids,
                    )
                )
        return resolved


def validate_backfill(
    gap: Gap, reading: Reading, policy: Optional[ContinuityPolicy] = None
) -> Tuple[bool, str]:
    """Check that a late record is a valid same-generation bridge for ``gap``.

    Valid means same station/line/generation, timestamp strictly inside the
    gap, and a counter value between the gap endpoint values (monotonic).
    Spacing is then re-checked by :func:`reconcile` over the full evidence set.
    """
    effective_policy = policy or ContinuityPolicy()
    if reading.station != gap.station or reading.line != gap.line:
        return False, "backfill belongs to a different station/line"
    if reading.generation != gap.generation:
        return False, (
            f"backfill generation {reading.generation!r} does not match gap "
            f"generation {gap.generation!r}"
        )
    if not (gap.start_time < reading.timestamp < gap.end_time):
        return False, "backfill timestamp is not inside the pending gap interval"
    if reading.value < gap.start_value - effective_policy.epsilon:
        return False, "backfill value is below the gap start counter value"
    if reading.value > gap.end_value + effective_policy.epsilon:
        return False, "backfill value is above the gap end counter value"
    return True, "valid same-generation backfill"


# ---------------------------------------------------------------------------
# Runnable scenario demo
# ---------------------------------------------------------------------------

DEMO_BASE_TIME = 1_796_860_800.0  # 2026-12-10 00:00:00 UTC, day-aligned
DEMO_CADENCE = 60.0


def _demo_readings() -> List[Reading]:
    base = DEMO_BASE_TIME
    return [
        Reading("A站", 100.0, base + 0, line="一号产线", generation="old", record_id="old-1"),
        Reading("A站", 110.0, base + 60, line="一号产线", generation="old", record_id="old-2"),
        Reading("A站", 3.0, base + 120, line="一号产线", generation="new", record_id="new-1"),
        Reading("A站", 8.0, base + 180, line="一号产线", generation="new", record_id="new-2"),
        Reading("A站", 12.0, base + 300, line="一号产线", generation="new", record_id="new-3"),
        Reading("B站", 1000.0, base + 0, line="二号产线", generation="steady", record_id="b-1"),
        Reading("B站", 1010.0, base + 60, line="二号产线", generation="steady", record_id="b-2"),
        Reading("B站", 1020.0, base + 120, line="二号产线", generation="steady", record_id="b-3"),
        Reading("B站", 1030.0, base + 180, line="二号产线", generation="steady", record_id="b-4"),
        Reading("B站", 1040.0, base + 240, line="二号产线", generation="steady", record_id="b-5"),
        Reading("B站", 1050.0, base + 300, line="二号产线", generation="steady", record_id="b-6"),
    ]


def _fmt_offset(base: float, timestamp: float) -> str:
    return f"+{format_number(timestamp - base)}s"


def render_demo(stress_count: int = 200_000) -> str:
    base = DEMO_BASE_TIME
    policy = ContinuityPolicy(max_gap=DEMO_CADENCE * 1.25)
    output: List[str] = []
    append = output.append

    append("发货日报 Counter 对账演示  (GSB1109-PERSONAL-62979)")
    append("=" * 64)
    append("场景: A站/一号产线 旧代 100@+0s, 110@+60s; 重启后新代 3@+120s,")
    append("      8@+180s; 较长间隔(120s, 缺一次采集)后 12@+300s。")
    append("      B站/二号产线(独立产线) 每60s 正常上报 1000..1050。")
    append("")

    initial = _demo_readings()
    shuffled = [
        initial[4], initial[0], initial[3], initial[9], initial[1],
        initial[6], initial[2], initial[5], initial[10], initial[7],
        initial[8],
    ]
    ledger = DailyReportLedger(policy=policy, window_seconds=86400.0)
    receipt = ledger.ingest(shuffled, batch_id="initial-batch")
    append("步骤1 初始来档(乱序到达; 另重复投递一条 new-2)")
    duplicate_delivery = [Reading.coerce(initial[3])]
    duplicate_receipt = ledger.ingest(duplicate_delivery, batch_id="duplicate-batch")
    append(
        f"  首轮回执 {receipt.receipt_id}: received={receipt.received} "
        f"accepted={receipt.accepted} duplicates={receipt.duplicates}"
    )
    append(
        f"  重复收件回执 {duplicate_receipt.batch_id}: "
        f"status={duplicate_receipt.items[0].status} "
        f"detail={duplicate_receipt.items[0].detail}"
    )
    append("")

    report = ledger.report()
    station_a = report.station("A站", "一号产线")
    station_b = report.station("B站", "二号产线")
    assert station_a is not None and station_b is not None

    append("步骤2 按站与真实连续区间对账(证据时间排序, 与到达顺序无关)")
    append(
        f"  A站/一号产线: 已证实际增长 confirmed_growth="
        f"{format_number(station_a.confirmed_growth)} "
        f"(旧代 10 + 新代可证 5); 尾间隔待核 pending_growth="
        f"{format_number(station_a.pending_growth)} (8->12 的 4)"
    )
    for gen in station_a.generations:
        seg_desc = "; ".join(
            f"[{_fmt_offset(base, seg.start_time)}..{_fmt_offset(base, seg.end_time)}]"
            f" growth={format_number(seg.growth)}"
            for seg in gen.segments
            if seg.kind == "continuous"
        ) or "(仅单点)"
        append(f"    代 {gen.generation}: 连续区间 {seg_desc}")
        for gap in gen.gaps:
            append(
                f"      缺口 {_fmt_offset(base, gap.start_time)}..{_fmt_offset(base, gap.end_time)} "
                f"时长={format_number(gap.duration)}s 跨口增量="
                f"{format_number(gap.observed_delta)} -> {gap.status}(待核, 不计零速)"
            )
        for zero in gen.effective_zeros:
            append(f"      有效零 {_fmt_offset(base, zero.start_time)}..{_fmt_offset(base, zero.end_time)}")
    for event in station_a.reset_events:
        append(
            f"    进程重启边界 {_fmt_offset(base, event.at_time)}: "
            f"{format_number(event.from_value)} -> {format_number(event.to_value)} "
            f"({event.reason}); 重启不是零速"
        )
    append(
        f"  B站/二号产线(独立): confirmed_growth="
        f"{format_number(station_b.confirmed_growth)} pending=0 缺口=0 "
        f"-> 与A站事件完全隔离, 保持正常"
    )
    append(
        f"  有效零: 主场景无同值相邻样本, effective_zeros=0; "
        f"重启边界与长缺口均未被画成零速(虚假零已排除)"
    )
    append("")

    window_id = ledger.window_id_for(base)
    snapshot = ledger.seal_window(window_id)
    readable = ledger.get_receipt("initial-batch")
    append("步骤3 封窗与回执可读性")
    append(
        f"  窗口 {window_id} 已封存; 早期回执仍可读: "
        f"{readable.batch_id} accepted={readable.accepted} "
        f"receipt={readable.receipt_id}"
    )
    frozen_a = snapshot.report.station("A站", "一号产线")
    assert frozen_a is not None
    append(
        f"  冻结的原日报快照 v{snapshot.version}: A站 confirmed="
        f"{format_number(frozen_a.confirmed_growth)} pending="
        f"{format_number(frozen_a.pending_growth)} (原日报保持 15/4)"
    )
    append("")

    backfill = Reading(
        "A站", 10.0, base + 240, line="一号产线",
        generation="new", record_id="new-backfill-1",
    )
    verdict_ok, reason_ok = validate_backfill(station_a.gaps[0], backfill, policy)
    backfill_receipt = ledger.ingest([backfill], batch_id="backfill-batch")
    revision = ledger.latest_revision(window_id)
    assert revision is not None
    revised_a = revision.report.station("A站", "一号产线")
    revised_b = revision.report.station("B站", "二号产线")
    append("步骤4 同代有效补档 (+240s 报 10, generation=new)")
    append(f"  补档校验: valid={verdict_ok} ({reason_ok})")
    append(
        f"  补档回执: status={backfill_receipt.items[0].status} "
        f"late_backfills={backfill_receipt.late_backfills}"
    )
    for resolved in revision.resolved_gaps:
        append(
            f"  新版 revision={revision.version} 确认尾段缺口 "
            f"[{_fmt_offset(base, resolved.start_time)}..{_fmt_offset(base, resolved.end_time)}] "
            f"其余增长={format_number(resolved.confirmed_delta)} "
            f"via {resolved.filling_record_ids}"
        )
    assert revised_a is not None and revised_b is not None
    append(
        f"  新版对账: A站新代增长=9 (3->8=5 + 尾段4), A站已证合计="
        f"{format_number(revised_a.confirmed_growth)}; pending="
        f"{format_number(revised_a.pending_growth)}"
    )
    append(
        f"  原快照不变: A站仍为 confirmed={format_number(frozen_a.confirmed_growth)} "
        f"pending={format_number(frozen_a.pending_growth)}; "
        f"独立B站仍为 confirmed={format_number(revised_b.confirmed_growth)}"
    )
    append("")

    wrong_gen = Reading(
        "A站", 10.0, base + 240, line="一号产线",
        generation="old", record_id="backfill-wrong-gen",
    )
    wrong_value = Reading(
        "A站", 13.0, base + 240, line="一号产线",
        generation="new", record_id="backfill-bad-value",
    )
    verdict_wrong_gen, reason_wrong_gen = validate_backfill(station_a.gaps[0], wrong_gen, policy)
    verdict_bad_value, reason_bad_value = validate_backfill(station_a.gaps[0], wrong_value, policy)
    append("步骤5 无效补档反例(不确认尾段)")
    append(f"  异代补档: valid={verdict_wrong_gen} ({reason_wrong_gen})")
    append(f"  越界值补档: valid={verdict_bad_value} ({reason_bad_value})")
    append("")

    def long_scroll() -> Iterable[Reading]:
        for index in range(stress_count):
            yield Reading(
                "长卷站",
                float(index),
                float(index * int(DEMO_CADENCE)),
                generation="scroll-gen",
                record_id=f"scroll-{index}",
            )

    stream = StreamingReconciler(ContinuityPolicy(max_gap=DEMO_CADENCE))
    stream_report = stream.feed(long_scroll()).report()
    scroll_station = stream_report.station("长卷站")
    assert scroll_station is not None
    append(f"步骤6 长卷流式对账 ({stress_count} 条跨历史观测, 有界内存)")
    append(
        f"  流式结果: 增长={format_number(scroll_station.confirmed_growth)} "
        f"(预期 {format_number(stress_count - 1)}); "
        f"保留区间记录数={stream.retained_record_count()} "
        f"(与历史长度无关); duplicate={stream.duplicate_records}"
    )
    append("")
    append("结论: 旧代实际增长 10; 新代当前可证 5, 尾段 4 待核;")
    append("      同代有效补档后新版确认尾段 4 (新代共 9, 站合计 19);")
    append("      原日报快照与独立产线全程不变; 重复/乱序按证据对账;")
    append("      封窗回执及时可读; 长卷流式状态不随历史增长。")
    return "\n".join(output)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m prometheus_client.counter_reconcile",
        description="Counter evidence reconciliation for the shipping daily report scenario.",
    )
    subparsers = parser.add_subparsers(dest="command")
    demo_parser = subparsers.add_parser("demo", help="run the GSB1109-62979 scenario")
    demo_parser.add_argument("--stress", type=int, default=200_000, help="long-scroll sample count")
    subparsers.add_parser("report", help="print the canonical scenario reconciliation report")
    args = parser.parse_args(argv)

    if args.command == "report":
        report = reconcile(_demo_readings(), ContinuityPolicy(max_gap=DEMO_CADENCE * 1.25))
        print(report.render_text())
        return 0
    if args.command == "demo":
        print(render_demo(stress_count=args.stress))
        return 0
    print(render_demo(stress_count=20_000))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
