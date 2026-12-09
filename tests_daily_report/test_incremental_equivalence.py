"""Incremental recomputation must match full recomputation cell-for-cell and
must re-query far fewer records than the full batch.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from daily_report.bench import run_performance_benchmark
from daily_report.model import SegmentRecord, grids_cell_equal
from daily_report.service import DailyReportService
from daily_report.store import MemoryStore

UTC = timezone.utc


def _small_dataset(
    service: DailyReportService,
    *,
    days_count: int = 5,
    device_count: int = 2,
    segments_per_day_device: int = 50,
):
    days = [date(2026, 1, 5) + timedelta(days=i) for i in range(days_count)]
    devices = [f"dev-{d}" for d in range(device_count)]
    service.ensure_devices(devices)
    for device_id in devices:
        service.register_device(device_id, timezone="UTC", anchor_hour=0)
    batch = []
    for day_index, day in enumerate(days):
        midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
        for device_id in devices:
            for i in range(segments_per_day_device):
                # 400s spacing / 100s duration keeps every segment inside
                # its UTC calendar day even for 200 segments (79.6k s).
                start = midnight + timedelta(seconds=i * 400)
                batch.append(
                    SegmentRecord(
                        segment_id=f"s-{day_index}-{device_id}-{i}",
                        device_id=device_id,
                        start=start,
                        end=start + timedelta(seconds=100),
                    )
                )
    service.add_segments(batch)
    return days


def test_incremental_matches_full_after_small_insert() -> None:
    store = MemoryStore()
    service = DailyReportService(store)
    days = _small_dataset(service)
    baseline = service.recompute_full(dates=days)
    v0 = service.sign_grid(baseline.cells, signer="t", revision_id="base")

    middle = days[2]
    midnight = datetime(middle.year, middle.month, middle.day, tzinfo=UTC)
    new_segment = SegmentRecord(
        segment_id="new-small",
        device_id="dev-0",
        start=midnight + timedelta(seconds=50000),
        end=midnight + timedelta(seconds=50060),
    )
    service.add_segment(new_segment)

    result = service.incremental_for_segment(new_segment, base=v0)
    assert result.affected_keys == [("dev-0", middle.isoformat())]

    full_after = service.recompute_full(dates=days)
    ok, diffs = grids_cell_equal(result.cells, full_after.cells)
    assert ok, diffs

    # Reused cells are the exact signed objects (no recomputation drift).
    assert result.cells[("dev-1", middle.isoformat())] is v0.account("dev-1", middle.isoformat())


def test_incremental_query_volume_is_fraction_of_full() -> None:
    store = MemoryStore()
    service = DailyReportService(store)
    days = _small_dataset(service, days_count=10, device_count=4, segments_per_day_device=50)
    baseline = service.recompute_full(dates=days)
    v0 = service.sign_grid(baseline.cells, signer="t")

    middle = days[1]
    midnight = datetime(middle.year, middle.month, middle.day, tzinfo=UTC)
    new_segment = SegmentRecord(
        segment_id="new-small-2",
        device_id="dev-1",
        start=midnight + timedelta(seconds=70000),
        end=midnight + timedelta(seconds=70030),
    )
    service.add_segment(new_segment)
    result = service.incremental_for_segment(new_segment, base=v0)

    per_day = 50  # segments per device/day in the generator
    total_before = 10 * 4 * per_day  # 2000
    # One affected day/device re-queries its 50 segments plus the new one;
    # the full batch is 2001 records after the insert.
    assert result.stats.segment_docs_fetched == per_day + 1
    assert result.stats.full_batch_segment_docs == total_before + 1
    assert result.stats.recheck_ratio < 0.1
    assert result.stats.recheck_ratio < 0.05


def test_segment_crossing_midnight_affects_two_shift_days() -> None:
    store = MemoryStore()
    service = DailyReportService(store)
    service.register_device("night-dev", timezone="UTC", anchor_hour=0)
    # Long segment crossing the UTC midnight boundary between Jan 5 and 6.
    crossing = SegmentRecord(
        segment_id="cross",
        device_id="night-dev",
        start=datetime(2026, 1, 5, 23, 0, tzinfo=UTC),
        end=datetime(2026, 1, 6, 1, 0, tzinfo=UTC),
    )
    keys = service.affected_keys_for_segment(crossing)
    assert keys == [("night-dev", "2026-01-05"), ("night-dev", "2026-01-06")]

    service.add_segment(crossing)
    baseline = service.recompute_full(dates=[date(2026, 1, 5), date(2026, 1, 6)])
    v0 = service.sign_grid(baseline.cells, signer="t")
    inc = service.recompute_incremental(keys, base=v0)
    full = service.recompute_full(dates=[date(2026, 1, 5), date(2026, 1, 6)])
    ok, diffs = grids_cell_equal(inc.cells, full.cells)
    assert ok, diffs
    # The 2h segment is split 1h/1h across the two day cells.
    assert inc.cells[("night-dev", "2026-01-05")].covered_ms == 3600 * 1000
    assert inc.cells[("night-dev", "2026-01-06")].covered_ms == 3600 * 1000


@pytest.mark.slow
def test_full_300k_benchmark_invariants() -> None:
    result = run_performance_benchmark(segments=300_000, days=30, devices=10)
    assert result.ratio_below_one_tenth, result.to_dict()
    assert result.ratio < 0.02  # observed ~0.33%; keep a tight margin
    assert result.cells_equal, result.equality_differences
    assert result.affected_cell_added_ms == 35_000
    assert result.incremental_fetched == 1_001
    assert result.full_fetched == 300_001
