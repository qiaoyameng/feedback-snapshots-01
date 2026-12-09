"""Pure half-open interval algebra over real UTC instants.

Every function here works on :class:`datetime` values normalized to UTC.
Intervals are half-open ``[start, end)`` so touching segments
(``[a, b)`` and ``[b, c)``) union into ``[a, c)`` without gaps.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .timegrid import as_utc


@dataclass(frozen=True, order=True)
class Interval:
    """A half-open time interval with aware UTC endpoints."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        start = as_utc(self.start)
        end = as_utc(self.end)
        if end <= start:
            raise ValueError(f"invalid interval: start={start!r} end={end!r}")
        # Frozen dataclass requires object.__setattr__ for normalization.
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    @property
    def duration_ms(self) -> int:
        return int((self.end - self.start).total_seconds() * 1000)

    @property
    def duration_seconds(self) -> float:
        return (self.end - self.start).total_seconds()

    def overlaps(self, other: Interval) -> bool:
        return self.start < other.end and other.start < self.end

    def intersection(self, other: Interval) -> Interval | None:
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        if end <= start:
            return None
        return Interval(start, end)

    def contains_instant(self, instant: datetime) -> bool:
        instant = as_utc(instant)
        return self.start <= instant < self.end

    def to_dict(self) -> dict:
        from .timegrid import to_iso

        return {"start_utc": to_iso(self.start), "end_utc": to_iso(self.end)}


def make_interval(start: datetime | str, end: datetime | str) -> Interval:
    from .timegrid import parse_instant

    return Interval(parse_instant(start), parse_instant(end))


def merge_intervals(intervals: list[Interval] | tuple[Interval, ...]) -> list[Interval]:
    """Return the disjoint union of ``intervals``, sorted by start."""
    valid = [iv for iv in intervals if iv is not None]
    if not valid:
        return []
    ordered = sorted(valid, key=lambda iv: (iv.start, iv.end))
    merged: list[Interval] = []
    for interval in ordered:
        if not merged:
            merged.append(interval)
            continue
        current = merged[-1]
        if interval.start <= current.end:
            # Overlap or touch: extend the current union.
            if interval.end > current.end:
                merged[-1] = Interval(current.start, interval.end)
        else:
            merged.append(interval)
    return merged


def union_duration_ms(intervals: list[Interval] | tuple[Interval, ...]) -> int:
    return sum(iv.duration_ms for iv in merge_intervals(intervals))


def raw_duration_ms(intervals: list[Interval] | tuple[Interval, ...]) -> int:
    """Sum of every input length (overlaps counted repeatedly)."""
    return sum(iv.duration_ms for iv in intervals)


def duplicated_duration_ms(intervals: list[Interval] | tuple[Interval, ...]) -> int:
    """Amount of time counted more than once by naive summation."""
    return max(0, raw_duration_ms(intervals) - union_duration_ms(intervals))


def clip_to_window(
    interval: Interval, window_start: datetime, window_end: datetime
) -> Interval | None:
    """Intersect ``interval`` with the half-open window."""
    clipped_start = max(interval.start, as_utc(window_start))
    clipped_end = min(interval.end, as_utc(window_end))
    if clipped_end <= clipped_start:
        return None
    return Interval(clipped_start, clipped_end)


def clip_many(
    intervals: list[Interval], window_start: datetime, window_end: datetime
) -> list[Interval]:
    return [
        clipped
        for interval in intervals
        if (clipped := clip_to_window(interval, window_start, window_end)) is not None
    ]


def subtract_union(window: Interval, pieces: list[Interval]) -> list[Interval]:
    """Return the parts of ``window`` not covered by the union of ``pieces``."""
    blocked = merge_intervals(pieces)
    remaining: list[Interval] = [window]
    for piece in blocked:
        next_remaining: list[Interval] = []
        for candidate in remaining:
            overlap = candidate.intersection(piece)
            if overlap is None:
                next_remaining.append(candidate)
                continue
            if candidate.start < overlap.start:
                next_remaining.append(Interval(candidate.start, overlap.start))
            if overlap.end < candidate.end:
                next_remaining.append(Interval(overlap.end, candidate.end))
        remaining = next_remaining
    return merge_intervals(remaining)


@dataclass(frozen=True)
class Partition:
    """A window partitioned into mutually exclusive categories (milliseconds)."""

    window_ms: int
    covered_ms: int
    explicit_downtime_ms: int
    unobserved_ms: int
    covered_intervals: list[Interval]
    downtime_intervals: list[Interval]
    unobserved_intervals: list[Interval]

    def __post_init__(self) -> None:
        total = self.covered_ms + self.explicit_downtime_ms + self.unobserved_ms
        if total != self.window_ms:
            raise ValueError(f"partition does not sum to window: {total} != {self.window_ms}")

    @property
    def covered_seconds(self) -> float:
        return self.covered_ms / 1000.0

    @property
    def explicit_downtime_seconds(self) -> float:
        return self.explicit_downtime_ms / 1000.0

    @property
    def unobserved_seconds(self) -> float:
        return self.unobserved_ms / 1000.0


def partition_window(
    window_start: datetime,
    window_end: datetime,
    observation_intervals: list[Interval],
    downtime_intervals: list[Interval],
) -> Partition:
    """Split a shift window into covered / explicit downtime / unobserved.

    Precedence: an interval with an actual observation is *covered* even
    if a downtime declaration overlaps it (the device provably emitted
    measurements).  Explicit downtime is only counted where no observation
    exists.  Everything else is *unobserved* -- never silently treated as
    downtime.  The three buckets always sum to the full window length,
    including 23/25-hour DST days.
    """
    window = Interval(as_utc(window_start), as_utc(window_end))
    covered = merge_intervals(clip_many(observation_intervals, window.start, window.end))
    downtime_clipped = merge_intervals(clip_many(downtime_intervals, window.start, window.end))
    # Observations take precedence over declared downtime: remove any
    # covered portion from the explicit downtime intervals.
    downtime_after_coverage: list[Interval] = []
    for piece in downtime_clipped:
        downtime_after_coverage.extend(subtract_union(piece, covered))
    downtime_effective = merge_intervals(downtime_after_coverage)
    unobserved = subtract_union(window, covered + downtime_effective)

    covered_ms = sum(iv.duration_ms for iv in covered)
    downtime_ms = sum(iv.duration_ms for iv in downtime_effective)
    unobserved_ms = sum(iv.duration_ms for iv in unobserved)
    return Partition(
        window_ms=window.duration_ms,
        covered_ms=covered_ms,
        explicit_downtime_ms=downtime_ms,
        unobserved_ms=unobserved_ms,
        covered_intervals=covered,
        downtime_intervals=downtime_effective,
        unobserved_intervals=unobserved,
    )
