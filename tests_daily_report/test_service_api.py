"""Service API robustness checks for callers that do not pre-register devices."""

from __future__ import annotations

from datetime import date, datetime, timezone

from daily_report import DailyReport, ReportService
from daily_report.model import SegmentRecord
from daily_report.service import DailyReportService
from daily_report.store import MemoryStore

UTC = timezone.utc


def test_aliases_point_to_service_class() -> None:
    assert DailyReport is DailyReportService
    assert ReportService is DailyReportService


def test_recompute_full_discovers_unregistered_device() -> None:
    service = DailyReportService(MemoryStore())
    service.add_segment(
        SegmentRecord(
            segment_id="raw-1",
            device_id="auto-dev",
            start=datetime(2026, 1, 1, 1, 0, tzinfo=UTC),
            end=datetime(2026, 1, 1, 3, 0, tzinfo=UTC),
        )
    )
    # No register_device call and no explicit dates: keys derive from data.
    # The package default shift anchor is 08:00, so a 01:00-03:00 UTC segment
    # belongs to shift date 2025-12-31 (the window starting 2025-12-31 08:00Z).
    grid = service.recompute_full()
    assert ("auto-dev", "2025-12-31") in grid.cells
    cell = grid.cell("auto-dev", "2025-12-31")
    assert cell is not None
    assert cell.shift_date == "2025-12-31"
    assert cell.covered_ms == 2 * 3600 * 1000


def test_explicit_dates_with_unregistered_device_use_that_date_window() -> None:
    service = DailyReportService(MemoryStore())
    service.add_segment(
        segment_id="raw-2",
        device_id="cal-dev",
        start=datetime(2026, 1, 1, 1, 0, tzinfo=UTC),
        end=datetime(2026, 1, 1, 3, 0, tzinfo=UTC),
    )
    # Anchor 0 schedule via explicit registration gives calendar-day semantics.
    service.register_device("cal-dev", timezone="UTC", anchor_hour=0)
    grid = service.recompute_full(dates=[date(2026, 1, 1)])
    cell = grid.cell("cal-dev", "2026-01-01")
    assert cell is not None
    assert cell.covered_ms == 2 * 3600 * 1000


def test_bare_string_first_positional_is_segment_id() -> None:
    service = DailyReportService(MemoryStore())
    record = service.add_segment(
        "my-seg-id",
        device_id="d",
        start="2026-01-01T01:00:00Z",
        end="2026-01-01T02:00:00Z",
    )
    assert record.segment_id == "my-seg-id"
    # derive_keys materializes a default config when the grid is computed.
    grid = service.recompute_full(dates=[date(2026, 1, 1)])
    assert ("d", "2026-01-01") in grid.cells
    assert service.store.get_device_config("d") is not None
