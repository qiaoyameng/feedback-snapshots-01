"""Scale and incremental-equivalence benchmark.

Generates ``segments`` measurement records spread over ``days`` shift days
and ``devices`` devices (default 300_000 / 30 / 10), signs a full baseline
report, inserts one small segment, and verifies:

1. the incremental re-query volume is below 10% of the full batch
   re-query volume (the brief's one-tenth requirement);
2. the incremental grid is cell-for-cell identical to a fresh full
   recomputation over the same state.

Works with :class:`MemoryStore` (default, no server) or any Store,
including :class:`~daily_report.mongo_store.MongoStore`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .model import SegmentRecord, grids_cell_equal
from .service import DailyReportService
from .store import MemoryStore, Store

UTC = timezone.utc


@dataclass
class BenchmarkResult:
    segments: int
    days: int
    devices: int
    generation_seconds: float
    full_baseline_seconds: float
    incremental_seconds: float
    full_after_seconds: float
    incremental_fetched: int
    full_fetched: int
    total_segments: int
    ratio: float
    ratio_below_one_tenth: bool
    cells_equal: bool
    equality_differences: list[str] = field(default_factory=list)
    affected_keys: list[str] = field(default_factory=list)
    affected_cell_added_ms: int = 0
    backend: str = "memory"

    def to_dict(self) -> dict[str, Any]:
        return {
            "segments_generated": self.segments,
            "days": self.days,
            "devices": self.devices,
            "generation_seconds": round(self.generation_seconds, 3),
            "full_baseline_seconds": round(self.full_baseline_seconds, 3),
            "incremental_seconds": round(self.incremental_seconds, 3),
            "full_after_seconds": round(self.full_after_seconds, 3),
            "incremental_segment_docs_fetched": self.incremental_fetched,
            "full_recompute_segment_docs_fetched": self.full_fetched,
            "total_segments_in_store": self.total_segments,
            "recheck_ratio": round(self.ratio, 6),
            "ratio_below_0.1": self.ratio_below_one_tenth,
            "incremental_grid_cell_identical_to_full": self.cells_equal,
            "equality_differences": self.equality_differences,
            "affected_keys": self.affected_keys,
            "affected_cell_added_ms": self.affected_cell_added_ms,
            "backend": self.backend,
        }


def generate_scale_dataset(
    service: DailyReportService,
    *,
    segments: int = 300_000,
    days: int = 30,
    devices: int = 10,
    start_date: date = date(2026, 1, 5),
) -> list[date]:
    """Deterministically generate uniformly spread short segments.

    Per device/day there are ``segments // (days*devices)`` segments placed
    on an 86-second grid with 40-second durations, all strictly inside the
    UTC calendar-day window (schedule anchor 0).
    """
    if segments % (days * devices) != 0:
        raise ValueError("segments must be divisible by days*devices for uniform spread")
    per_day_device = segments // (days * devices)
    dates = [start_date + timedelta(days=i) for i in range(days)]
    service.ensure_devices([f"dev-{d:02d}" for d in range(devices)])
    for device_id in (f"dev-{d:02d}" for d in range(devices)):
        service.register_device(device_id, timezone="UTC", anchor_hour=0)
    batch: list[SegmentRecord] = []
    for day_index, day in enumerate(dates):
        midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
        for device_index in range(devices):
            device_id = f"dev-{device_index:02d}"
            for i in range(per_day_device):
                start_offset = i * 86  # seconds; last start 999*86=85914
                start = midnight + timedelta(seconds=start_offset)
                end = start + timedelta(seconds=40)
                batch.append(
                    SegmentRecord(
                        segment_id=f"seg-{day_index:02d}-{device_index:02d}-{i:04d}",
                        device_id=device_id,
                        start=start,
                        end=end,
                        source="bench-generator",
                    )
                )
    service.store.insert_segments(batch)
    return dates


def run_performance_benchmark(
    store: Store | None = None,
    *,
    segments: int = 300_000,
    days: int = 30,
    devices: int = 10,
    backend: str = "memory",
) -> BenchmarkResult:
    store = store or MemoryStore()
    service = DailyReportService(store)

    t0 = time.perf_counter()
    dates = generate_scale_dataset(service, segments=segments, days=days, devices=devices)
    gen_seconds = time.perf_counter() - t0

    t0 = time.perf_counter()
    baseline = service.recompute_full(dates=dates)
    full_baseline_seconds = time.perf_counter() - t0
    v0 = service.sign_grid(baseline.cells, signer="bench", revision_id="bench-baseline")

    # One small new segment placed inside a known 46s gap of dev-00 on the
    # middle day: generator segment i=400 is [34400, 34440)s; next starts
    # at 34486.  New segment [34445, 34480) adds exactly 35 seconds.
    middle_day = dates[days // 2]
    midnight = datetime(middle_day.year, middle_day.month, middle_day.day, tzinfo=UTC)
    new_segment = SegmentRecord(
        segment_id="seg-new-small-incremental",
        device_id="dev-00",
        start=midnight + timedelta(seconds=34445),
        end=midnight + timedelta(seconds=34480),
        source="late-small-upload",
    )
    service.add_segment(new_segment)
    baseline_cell_before = v0.account("dev-00", middle_day.isoformat())
    covered_before = baseline_cell_before.covered_ms if baseline_cell_before else 0

    t0 = time.perf_counter()
    incremental = service.incremental_for_segment(new_segment, base=v0)
    inc_seconds = time.perf_counter() - t0

    t0 = time.perf_counter()
    full_after = service.recompute_full(dates=dates)
    full_after_seconds = time.perf_counter() - t0

    ok, diffs = grids_cell_equal(incremental.cells, full_after.cells)
    affected_cell = incremental.cells[("dev-00", middle_day.isoformat())]
    added_ms = affected_cell.covered_ms - covered_before

    inc_fetched = incremental.stats.segment_docs_fetched
    full_fetched = full_after.stats.segment_docs_fetched
    total = service.store.count_segments()
    ratio = inc_fetched / full_fetched if full_fetched else 0.0

    return BenchmarkResult(
        segments=segments,
        days=days,
        devices=devices,
        generation_seconds=gen_seconds,
        full_baseline_seconds=full_baseline_seconds,
        incremental_seconds=inc_seconds,
        full_after_seconds=full_after_seconds,
        incremental_fetched=inc_fetched,
        full_fetched=full_fetched,
        total_segments=total,
        ratio=ratio,
        ratio_below_one_tenth=ratio < 0.1,
        cells_equal=ok,
        equality_differences=diffs,
        affected_keys=[f"{d}@{dt}" for d, dt in incremental.affected_keys],
        affected_cell_added_ms=added_ms,
        backend=backend,
    )


def format_benchmark_report(result: BenchmarkResult) -> str:
    data = result.to_dict()
    ratio_status = "PASS" if data["ratio_below_0.1"] else "FAIL"
    equality_status = "PASS" if data["incremental_grid_cell_identical_to_full"] else "FAIL"
    final_ok = (
        result.ratio_below_one_tenth
        and result.cells_equal
        and result.affected_cell_added_ms == 35000
    )
    lines = [
        "Daily report scale / incremental equivalence benchmark",
        "=" * 52,
        f"backend:                 {data['backend']}",
        f"segments:                {data['segments_generated']:,}",
        f"days x devices:          {data['days']} x {data['devices']}",
        f"generation:              {data['generation_seconds']}s",
        f"full baseline recompute: {data['full_baseline_seconds']}s",
        f"incremental recompute:   {data['incremental_seconds']}s",
        f"full after insert:       {data['full_after_seconds']}s",
        "-" * 52,
        f"incremental re-query:    {data['incremental_segment_docs_fetched']:,} segments",
        f"full batch re-query:     {data['full_recompute_segment_docs_fetched']:,} segments",
        f"recheck ratio:           {data['recheck_ratio']:.4%} (limit 10%)",
        f"ratio < 10%:             {ratio_status}",
        f"cells identical:         {equality_status}",
        f"new coverage added:      {data['affected_cell_added_ms']} ms (expected 35000)",
        f"affected keys:           {data['affected_keys']}",
        "=" * 52,
        f"RESULT: {'PASS' if final_ok else 'FAIL'}",
    ]
    if result.equality_differences:
        lines.append(f"differences: {result.equality_differences}")
    return "\n".join(lines)
