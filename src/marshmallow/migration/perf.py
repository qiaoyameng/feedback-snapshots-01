"""Measurement helpers for the migration's non-functional acceptance bounds.

Two budgets are verified with real runs rather than asserted by inspection:

* :func:`measure_old_request_overhead` compares p95 latency of a normal old
  request on the untouched legacy endpoint against the same request through the
  gateway's non-cohort fast path.  The budget is a p95 slowdown of at most 20%.
* :func:`measure_retry_memory` runs a large streaming backfill with injected
  first-attempt batch failures and measures the traced Python peak of the
  scan/retry working set.  The budget is an extra peak of at most 64 MiB.
"""

from __future__ import annotations

import gc
import resource
import sys
import time
import tracemalloc
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .backfill import (
    BackfillRunner,
    Batch,
    ListOldSource,
    OldRecord,
    SqliteOldSource,
)
from .gateway import CompatibilityGateway, LegacyOldEndpoint, MigrationCohort
from .ledger import ReconciliationLedger
from .quantity import MIB, OLD_REQUEST_P95_OVERHEAD_LIMIT, RETRY_EXTRA_PEAK_LIMIT_BYTES

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True)
class LatencyReport:
    samples: int
    baseline_p50_ns: int
    baseline_p95_ns: int
    gateway_p50_ns: int
    gateway_p95_ns: int
    p95_ratio: float

    @property
    def within_budget(self) -> bool:
        return self.p95_ratio <= OLD_REQUEST_P95_OVERHEAD_LIMIT


def _percentile_ns(samples_ns: list[int], percentile: float) -> int:
    ordered = sorted(samples_ns)
    index = min(len(ordered) - 1, max(0, round(percentile * len(ordered))) - 1)
    return ordered[index]


def old_request_payload(request_id: str = "perf-req-1") -> dict[str, Any]:
    """A representative normal v1 grams request for a non-migrating warehouse."""
    return {
        "request_id": request_id,
        "warehouse_id": "wh-untouched",
        "device_id": "scale-normal",
        "item_id": "rice",
        "metric": "weight",
        "grams": 1250,
    }


def measure_old_request_overhead(
    *,
    iterations: int = 12_000,
    warmup: int = 2_000,
) -> LatencyReport:
    """Paired interleaved timing of legacy vs gateway fast path.

    Each iteration times the baseline legacy handler and then the gateway path
    for the same non-cohort entity, so machine noise affects both arms similarly.
    Garbage collection is disabled during measurement to remove GC pauses from
    the p95 comparison.
    """
    baseline = LegacyOldEndpoint()
    # Cohort contains only a different warehouse: benchmark traffic is outside
    # migration scope and must take the lean delegation path.
    gateway = CompatibilityGateway(
        ReconciliationLedger(),
        cohort=MigrationCohort(warehouses=frozenset({"wh-under-migration"})),
    )
    payload = old_request_payload()

    for _ in range(warmup):
        baseline.handle(payload)
        gateway.handle_v1(payload)

    baseline_samples: list[int] = []
    gateway_samples: list[int] = []
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for _ in range(iterations):
            start = time.perf_counter_ns()
            baseline.handle(payload)
            baseline_samples.append(time.perf_counter_ns() - start)

            start = time.perf_counter_ns()
            gateway.handle_v1(payload)
            gateway_samples.append(time.perf_counter_ns() - start)
    finally:
        if gc_was_enabled:
            gc.enable()

    baseline_p50 = _percentile_ns(baseline_samples, 0.50)
    baseline_p95 = _percentile_ns(baseline_samples, 0.95)
    gateway_p50 = _percentile_ns(gateway_samples, 0.50)
    gateway_p95 = _percentile_ns(gateway_samples, 0.95)

    return LatencyReport(
        samples=iterations,
        baseline_p50_ns=baseline_p50,
        baseline_p95_ns=baseline_p95,
        gateway_p50_ns=gateway_p50,
        gateway_p95_ns=gateway_p95,
        p95_ratio=_ratio(gateway_p95, baseline_p95),
    )


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else float("inf")


@dataclass(frozen=True)
class MemoryReport:
    records: int
    batch_size: int
    retried_batches: int
    max_retry_queue: int
    traced_peak_bytes: int
    rss_peak_bytes: int
    limit_bytes: int = RETRY_EXTRA_PEAK_LIMIT_BYTES

    @property
    def within_budget(self) -> bool:
        return self.traced_peak_bytes <= self.limit_bytes


def _retry_failure_policy(fail_every: int = 3) -> Any:
    def policy(batch: Batch, attempt: int) -> bool:
        # First attempt of every Nth batch fails transiently; retry succeeds.
        return attempt == 1 and batch.cursor.batch_no % fail_every == 0

    return policy


def measure_retry_memory(
    *,
    record_count: int = 120_000,
    batch_size: int = 128,
    fail_every: int = 3,
    sqlite_path: str | Path | None = None,
) -> MemoryReport:
    """Run a large backfill with retry churn and measure the extra peak.

    The sink discards records (counts only) so the measured peak is the
    migration runner/source/retry machinery itself -- exactly the "migration
    lagging retry extra peak" budget.  Use a SQLite source when a path is given
    (or a temp file by the caller); otherwise an in-memory list source is used.
    """
    records = [
        OldRecord(
            id=index + 1,
            warehouse_id=f"wh-{index % 8}",
            device_id=f"scale-{index % 32}",
            item_id=f"item-{index % 256}",
            grams=1000 + (index % 5000),
        )
        for index in range(record_count)
    ]

    source: Any
    owns_source = False
    if sqlite_path is not None:
        source = SqliteOldSource.create_and_populate(sqlite_path, records)
        owns_source = True
    else:
        source = ListOldSource(records)

    applied = 0

    def discard_sink(batch_records: list[OldRecord]) -> None:
        nonlocal applied
        applied += len(batch_records)

    runner = BackfillRunner(
        source,
        discard_sink,
        batch_size=batch_size,
        max_attempts=4,
        failure_policy=_retry_failure_policy(fail_every),
    )

    gc.collect()
    tracemalloc.start()
    try:
        report = runner.run()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        if owns_source:
            source.close()

    rss_peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "linux":
        rss_peak_bytes = rss_peak * 1024  # Linux reports KiB
    else:
        rss_peak_bytes = rss_peak  # macOS reports bytes

    if not report.succeeded:
        raise RuntimeError(f"backfill did not succeed: {report.failed_cursors}")
    if applied != record_count:
        raise RuntimeError(f"applied {applied} records but source had {record_count}")

    return MemoryReport(
        records=record_count,
        batch_size=batch_size,
        retried_batches=report.retried_batches,
        max_retry_queue=report.max_retry_queue,
        traced_peak_bytes=peak,
        rss_peak_bytes=rss_peak_bytes,
    )


def format_bytes(num_bytes: int) -> str:
    return f"{num_bytes / MIB:.2f} MiB"
