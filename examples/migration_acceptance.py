"""Run the dual-generation metering migration acceptance narrative.

Usage (from the repository root, with the project virtualenv)::

    .venv/bin/python examples/migration_acceptance.py

The script drives old v1 grams requests, new v2 amount+unit requests,
interleaved retries, conflicts, explicit clears, close/reopen, rollback replay,
streaming backfill and the two non-functional budgets.  It prints one line per
verification check plus the measured p95/memory numbers and exits non-zero if
any check fails.
"""

from __future__ import annotations

import sys

from marshmallow.migration.acceptance import run_acceptance
from marshmallow.migration.perf import format_bytes


def main() -> int:
    report = run_acceptance()

    print("=" * 78)
    print("GSB1109-PERSONAL-62902 · v1 grams <-> v2 quantity migration acceptance")
    print(f"workdir: {report.workdir}")
    print("=" * 78)
    for check in report.checks:
        mark = "PASS" if check.passed else "FAIL"
        print(f"[{mark}] {check.name}")
        if check.detail:
            print(f"       {check.detail}")

    print("-" * 78)
    if report.latency is not None:
        latency = report.latency
        print(
            "old-request p95 overhead: "
            f"legacy={latency.baseline_p95_ns / 1000:.2f} us "
            f"gateway-fast={latency.gateway_p95_ns / 1000:.2f} us "
            f"ratio={latency.p95_ratio:.3f} (budget <= 1.20, "
            f"{'OK' if latency.within_budget else 'EXCEEDED'})"
        )
    if report.memory is not None:
        memory = report.memory
        print(
            "retry extra peak: "
            f"traced={format_bytes(memory.traced_peak_bytes)} "
            f"process-rss-peak={format_bytes(memory.rss_peak_bytes)} "
            f"records={memory.records} retried_batches={memory.retried_batches} "
            f"max_retry_queue={memory.max_retry_queue} "
            f"(budget <= 64.00 MiB, {'OK' if memory.within_budget else 'EXCEEDED'})"
        )
    if report.backfill_report is not None:
        print(f"backfill: {report.backfill_report}")
    print("-" * 78)
    print(
        f"result: {len(report.checks) - len(report.failed_checks())}/"
        f"{len(report.checks)} checks passed"
    )
    if report.ok:
        print(
            "ACCEPTANCE VERIFIED: old reports and new ledger reconcile to the same entities."
        )
        return 0
    print("ACCEPTANCE FAILED:")
    for failed in report.failed_checks():
        print(f"  - {failed.name}: {failed.detail}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
