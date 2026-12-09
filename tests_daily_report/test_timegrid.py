"""Tests for local shift windows and DST-safe time mapping."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from daily_report.timegrid import (
    ShiftSchedule,
    as_utc,
    fallback_repeated_hour_utc,
    parse_instant,
)

UTC = timezone.utc


def test_utc_anchor_window_is_calendar_day() -> None:
    schedule = ShiftSchedule(timezone_name="UTC", anchor_hour=0)
    window = schedule.window_for_date(date(2026, 1, 5))
    assert window.start_utc == datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    assert window.end_utc == datetime(2026, 1, 6, 0, 0, tzinfo=UTC)
    assert window.window_ms == 24 * 3600 * 1000


def test_new_york_fallback_window_is_25_hours() -> None:
    schedule = ShiftSchedule("America/New_York", anchor_hour=8)
    # Shift day 2026-10-31 starts 08:00 EDT (12:00Z) and ends 08:00 EST
    # on 2026-11-01 (13:00Z) because the clock falls back at 02:00 local.
    window = schedule.window_for_date(date(2026, 10, 31))
    assert window.start_utc == datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
    assert window.end_utc == datetime(2026, 11, 1, 13, 0, tzinfo=UTC)
    assert window.window_ms == 25 * 3600 * 1000


def test_new_york_spring_forward_window_is_23_hours() -> None:
    schedule = ShiftSchedule("America/New_York", anchor_hour=8)
    # The spring-forward jump happens at 02:00 local on 2026-03-08.  The
    # shift day starting 2026-03-07 08:00 EST (=13:00Z) ends at
    # 2026-03-08 08:00 EDT (=12:00Z), so the window contains the missing
    # wall hour and is 23 real hours long.
    window = schedule.window_for_date(date(2026, 3, 7))
    assert window.start_utc == datetime(2026, 3, 7, 13, 0, tzinfo=UTC)
    assert window.end_utc == datetime(2026, 3, 8, 12, 0, tzinfo=UTC)
    assert window.window_ms == 23 * 3600 * 1000
    # The anchor-aligned window for the transition day itself starts after
    # the jump and is a normal 24h span.
    transition_day_window = schedule.window_for_date(date(2026, 3, 8))
    assert transition_day_window.window_ms == 24 * 3600 * 1000


def test_fallback_repeated_wall_hour_maps_to_two_disjoint_utc_hours() -> None:
    first, second = fallback_repeated_hour_utc("America/New_York", date(2026, 11, 1), 1)
    assert first == datetime(2026, 11, 1, 5, 0, tzinfo=UTC)  # 01:00 EDT (fold 0)
    assert second == datetime(2026, 11, 1, 6, 0, tzinfo=UTC)  # 01:00 EST (fold 1)
    assert second - first == timedelta(hours=1)
    assert first + timedelta(hours=1) == second  # touch, no overlap in real time


def test_berlin_fallback_also_duplicates_wall_hour() -> None:
    first, second = fallback_repeated_hour_utc("Europe/Berlin", date(2026, 10, 25), 2)
    # CEST UTC+2 -> 00:00Z; CET UTC+1 -> 01:00Z.
    assert first == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)
    assert second == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)


def test_night_shift_crossing_midnight_belongs_to_anchor_shift_day() -> None:
    schedule = ShiftSchedule("America/New_York", anchor_hour=8)
    # Night shift 2026-10-31 20:00 EDT -> 2026-11-01 08:00 EST.
    night_start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)  # Oct31 20:00 EDT
    night_end = datetime(2026, 11, 1, 13, 0, tzinfo=UTC)  # Nov1 08:00 EST
    keys = schedule.windows_intersecting(night_start, night_end)
    assert [w.key for w in keys] == ["2026-10-31"]
    assert schedule.shift_date_of_instant(night_start) == date(2026, 10, 31)
    assert schedule.shift_date_of_instant(night_end - timedelta(seconds=1)) == date(2026, 10, 31)


def test_interval_before_anchor_assigned_to_previous_shift_day() -> None:
    schedule = ShiftSchedule("UTC", anchor_hour=8)
    # 02:00 UTC on Jan 5 is before the 08:00 anchor -> shift date Jan 4.
    instant = datetime(2026, 1, 5, 2, 0, tzinfo=UTC)
    assert schedule.shift_date_of_instant(instant) == date(2026, 1, 4)
    windows = schedule.windows_intersecting(
        datetime(2026, 1, 5, 1, 0, tzinfo=UTC),
        datetime(2026, 1, 5, 3, 0, tzinfo=UTC),
    )
    assert [w.key for w in windows] == ["2026-01-04"]


def test_windows_intersecting_long_interval_returns_all_spanned() -> None:
    schedule = ShiftSchedule("UTC", anchor_hour=0)
    windows = schedule.windows_intersecting(
        datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        datetime(2026, 1, 3, 12, 0, tzinfo=UTC),
    )
    assert [w.key for w in windows] == ["2026-01-01", "2026-01-02", "2026-01-03"]


def test_naive_datetime_assumed_utc_and_iso_z_parsed() -> None:
    naive = datetime(2026, 1, 1, 0, 0)
    assert as_utc(naive) == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert parse_instant("2026-01-01T00:00:00Z") == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert parse_instant(1767225600.0) is not None


def test_invalid_timezone_rejected() -> None:
    with pytest.raises(Exception):
        ShiftSchedule(timezone_name="Not/A/Zone")
    with pytest.raises(ValueError):
        ShiftSchedule(anchor_hour=24)
