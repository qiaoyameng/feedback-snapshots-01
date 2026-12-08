"""Non-functional acceptance benchmark for the migration compatibility layer.

Verifies the two hard budgets from the task brief with real measurements:

1. Normal old (v1) requests that are outside the migration cohort take the lean
   legacy fast path; their p95 latency must not slow down by more than 20%
   relative to the untouched legacy endpoint.
2. A streaming backfill with injected first-attempt batch failures (migration
   lagging + retry churn) must keep the extra Python peak below 64 MiB; retry
   state holds cursors only and batches are re-read from the source.

Run from the repository root::

    .venv/bin/python performance/migration_compat_bench.py

The process exits non-zero if either budget is exceeded.
"""

# ruff: noqa: T201
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from marshmallow.migration.perf import (
    format_bytes,
    measure_old_request_overhead,
    measure_retry_memory,
)
from marshmallow.migration.quantity import (
    MIB,
    OLD_REQUEST_P95_OVERHEAD_LIMIT,
    RETRY_EXTRA_PEAK_LIMIT_BYTES,
)


def main() -> int:
    print("=" * 72)
    print("Migration compatibility NFR benchmark")
    print("=" * 72)

    latency = measure_old_request_overhead(iterations=12_000, warmup=2_000)
    print(
        "old-request p95 (non-migrating cohort, paired interleaved timing):\n"
        f"  legacy endpoint : p50={latency.baseline_p50_ns / 1000:8.2f} us "
        f"p95={latency.baseline_p95_ns / 1000:8.2f} us\n"
        f"  gateway fast path: p50={latency.gateway_p50_ns / 1000:8.2f} us "
        f"p95={latency.gateway_p95_ns / 1000:8.2f} us\n"
        f"  p95 ratio       : {latency.p95_ratio:.3f} "
        f"(budget <= {OLD_REQUEST_P95_OVERHEAD_LIMIT:.2f}) "
        f"-> {'PASS' if latency.within_budget else 'FAIL'}"
    )

    with tempfile.TemporaryDirectory(prefix="migration-bench-") as tmp:
        memory = measure_retry_memory(
            record_count=120_000,
            batch_size=128,
            fail_every=3,
            sqlite_path=Path(tmp) / "retry-source.sqlite",
        )
    print(
        "streaming backfill retry peak (120k rows, every 3rd batch fails once):\n"
        f"  traced Python peak : {format_bytes(memory.traced_peak_bytes)} "
        f"(budget <= {format_bytes(RETRY_EXTRA_PEAK_LIMIT_BYTES)}) "
        f"-> {'PASS' if memory.within_budget else 'FAIL'}\n"
        f"  process RSS peak   : {format_bytes(memory.rss_peak_bytes)} "
        "(process-wide, informational)\n"
        f"  retried batches    : {memory.retried_batches}\n"
        f"  max retry queue    : {memory.max_retry_queue} cursor tokens"
    )

    print("-" * 72)
    ok = latency.within_budget and memory.within_budget
    print("NFR VERIFIED" if ok else "NFR BUDGET EXCEEDED")
    if memory.traced_peak_bytes > RETRY_EXTRA_PEAK_LIMIT_BYTES:
        print(
            f"  retry peak {memory.traced_peak_bytes / MIB:.2f} MiB > "
            f"{RETRY_EXTRA_PEAK_LIMIT_BYTES / MIB:.0f} MiB"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
