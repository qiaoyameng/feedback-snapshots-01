"""Tests for pure interval union / clipping / partition algebra."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from daily_report.intervals import (
    Interval,
    clip_to_window,
    duplicated_duration_ms,
    merge_intervals,
    partition_window,
    subtract_union,
    union_duration_ms,
)

UTC = timezone.utc


def t(hour: int, minute: int = 0, day: int = 1) -> datetime:
    base = datetime(2026, 1, day, 0, 0, tzinfo=UTC)
    return base + timedelta(hours=hour, minutes=minute)


def iv(start_h: int, end_h: int) -> Interval:
    return Interval(t(start_h), t(end_h))


def test_merge_overlapping_and_touching() -> None:
    merged = merge_intervals([iv(1, 3), iv(2, 4), iv(4, 5)])
    assert merged == [Interval(t(1), t(5))]


def test_merge_disjoint_sorted() -> None:
    merged = merge_intervals([iv(9, 10), iv(1, 2), iv(3, 5)])
    assert [m.start.hour for m in merged] == [1, 3, 9]
    assert union_duration_ms([iv(9, 10), iv(1, 2), iv(3, 5)]) == 4 * 3600 * 1000


def test_duplicated_duration_counts_overlap_only() -> None:
    intervals = [iv(1, 4), iv(2, 5)]  # overlap [2,4) = 2h
    assert duplicated_duration_ms(intervals) == 2 * 3600 * 1000


def test_invalid_interval_rejected() -> None:
    with pytest.raises(ValueError):
        Interval(t(5), t(5))
    with pytest.raises(ValueError):
        Interval(t(6), t(5))


def test_clip_to_window() -> None:
    window_start, window_end = t(8), t(24)
    assert clip_to_window(iv(0, 12), window_start, window_end) == Interval(t(8), t(12))
    assert clip_to_window(iv(20, 26), window_start, window_end) == Interval(t(20), t(24))
    assert clip_to_window(iv(0, 8), window_start, window_end) is None  # touch only


def test_subtract_union_holes() -> None:
    window = iv(0, 24)
    remaining = subtract_union(window, [iv(2, 4), iv(10, 12)])
    assert remaining == [iv(0, 2), iv(4, 10), iv(12, 24)]


def test_partition_three_buckets_sum_to_window() -> None:
    partition = partition_window(
        t(0),
        t(24),
        observation_intervals=[iv(1, 5), iv(6, 9)],
        downtime_intervals=[iv(10, 12)],
    )
    assert partition.covered_ms == 7 * 3600 * 1000
    assert partition.explicit_downtime_ms == 2 * 3600 * 1000
    assert partition.unobserved_ms == 15 * 3600 * 1000
    assert (
        partition.covered_ms + partition.explicit_downtime_ms + partition.unobserved_ms
    ) == partition.window_ms


def test_partition_observation_takes_precedence_over_downtime() -> None:
    # Downtime declaration overlaps an actual observation: coverage wins and
    # the overlapping part is not counted as downtime.
    partition = partition_window(
        t(0),
        t(10),
        observation_intervals=[iv(2, 6)],
        downtime_intervals=[iv(4, 8)],
    )
    assert partition.covered_ms == 4 * 3600 * 1000
    assert partition.explicit_downtime_ms == 2 * 3600 * 1000  # [6,8)
    assert partition.unobserved_ms == 4 * 3600 * 1000  # [0,2)+[8,10)


def test_partition_dst_25_hour_window_sums() -> None:
    # 25-hour fall-back window expressed as real UTC instants.
    start = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
    end = datetime(2026, 11, 1, 13, 0, tzinfo=UTC)
    partition = partition_window(
        start,
        end,
        observation_intervals=[
            Interval(
                datetime(2026, 11, 1, 5, 0, tzinfo=UTC), datetime(2026, 11, 1, 6, 0, tzinfo=UTC)
            ),
            Interval(
                datetime(2026, 11, 1, 6, 0, tzinfo=UTC), datetime(2026, 11, 1, 7, 0, tzinfo=UTC)
            ),
        ],
        downtime_intervals=[],
    )
    assert partition.window_ms == 25 * 3600 * 1000
    assert partition.covered_ms == 2 * 3600 * 1000
    assert partition.unobserved_ms == 23 * 3600 * 1000
