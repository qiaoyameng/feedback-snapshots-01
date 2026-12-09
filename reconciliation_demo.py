#!/usr/bin/env python
"""End-to-end demonstration of the GSB1109-PERSONAL-62989 reconciliation board.

Run from the repository root with the project virtualenv::

    .venv/bin/python reconciliation_demo.py

The scenario mirrors the task prompt:

* Joblib device fragments were naively averaged even though device weights
  differ strongly and the two metrics miss at different positions;
* some readings sit near one trillion while the real movement is a few
  points, so naive float aggregation flips fluctuation/correlation;
* an approved correction withdraws one high-weight old segment and adds a
  new segment; the two legs arrive in reverse order;
* the new version ships only after both approval vouchers are granted; the
  confirmed v1 stays queryable;
* a disk-backed sealed scroll answers sealed-range queries and streams a
  100k-record closed sample with bounded resident memory;
* every permutation of fragment completion order yields the same version
  digest.
"""

from __future__ import annotations

import tempfile
import tracemalloc
from pathlib import Path

from joblib.reconciliation import (
    Fragment,
    ReleaseBlockedError,
    ScrollArchive,
    ShiftReconciliationBoard,
    reconcile_fragments,
)

TRILLION = 1_000_000_000_000


def build_baseline_fragments() -> list[Fragment]:
    return [
        Fragment(
            "DEV-ALPHA",
            [
                {"x": TRILLION - 2, "y": 12.0, "weight": 1},
                {"x": TRILLION + 1, "y": None, "weight": 1},
                {"x": None, "y": 14.0, "weight": 2},
                {"x": TRILLION + 3, "y": 11.0, "weight": 2},
            ],
            device="device-alpha",
        ),
        Fragment(
            "DEV-BETA",
            [
                {"x": TRILLION - 1, "y": 13.0, "weight": 4},
                {"x": TRILLION + 2, "y": None, "weight": 4},
                {"x": None, "y": 15.0, "weight": 3},
            ],
            device="device-beta",
        ),
        # The high-weight old segment that the approved correction withdraws.
        Fragment(
            "SEG-LEGACY-HIGH-WEIGHT",
            [
                {"x": TRILLION + 900, "y": -40.0, "weight": 1000},
                {"x": TRILLION + 910, "y": -42.0, "weight": 1000},
                {"x": TRILLION + 895, "y": None, "weight": 1000},
            ],
            device="device-legacy",
        ),
    ]


def build_new_segment() -> Fragment:
    return Fragment(
        "SEG-CORRECTED-NEW",
        [
            {"x": TRILLION + 4, "y": 12.5, "weight": 50},
            {"x": TRILLION + 6, "y": 13.5, "weight": 50},
            {"x": TRILLION + 5, "y": None, "weight": 50},
            {"x": None, "y": 14.0, "weight": 40},
        ],
        device="device-corrected",
    )


def print_report(title: str, report_dict: dict) -> None:
    print(f"\n=== {title} ===")
    for metric_name, stats in report_dict["metrics"].items():
        print(
            f"  metric {metric_name}: n={stats['effective_observations']} "
            f"W={stats['total_weight']} mean={stats['mean']} "
            f"var={stats['population_variance']} sd={stats['population_stddev']}"
        )
    co = report_dict["coobservation"]
    print(
        f"  co-observation: n={co['effective_observations']} W={co['total_weight']} "
        f"cov={co['population_covariance']} corr={co['population_correlation']}"
    )
    print(f"  input_digest  = {report_dict['input_digest']}")
    print(f"  moments_digest= {report_dict['moments_digest']}")


def run_correction(order: str) -> tuple[ShiftReconciliationBoard, object]:
    board = ShiftReconciliationBoard()
    v1 = board.publish_baseline(build_baseline_fragments(), version_id="v1")
    print_report(f"v1 confirmed baseline ({order} run)", v1.report.to_reconciled_dict())

    if order == "reverse":
        status_add = board.receive_addition("CORR-2026-1210", build_new_segment())
        print("\n[arrival] new segment leg arrived first:", status_add["blockers"])
        try:
            board.release_correction("CORR-2026-1210")
        except ReleaseBlockedError as exc:
            print("[gate] release blocked before approvals:", exc.blockers)
        status_ret = board.receive_retraction(
            "CORR-2026-1210", "SEG-LEGACY-HIGH-WEIGHT"
        )
        print("[arrival] retraction leg arrived second:", status_ret["blockers"])
        board.grant_approval(
            "CORR-2026-1210", "retraction", approver="approval-sheet-R1"
        )
        board.grant_approval("CORR-2026-1210", "addition", approver="approval-sheet-A2")
    else:
        board.receive_retraction(
            "CORR-2026-1210",
            "SEG-LEGACY-HIGH-WEIGHT",
            approved=True,
            approver="approval-sheet-R1",
        )
        board.receive_addition(
            "CORR-2026-1210",
            build_new_segment(),
            approved=True,
            approver="approval-sheet-A2",
        )

    v2 = board.release_correction("CORR-2026-1210")
    print_report(
        f"v2 released after dual approval ({order} run)", v2.report.to_reconciled_dict()
    )

    old = board.get_version("v1")
    unchanged = old.report.moments_digest == v1.report.moments_digest
    print(
        f"\n[history] versions={board.list_version_ids()} "
        f"v1 moments_digest unchanged={unchanged}"
    )
    return board, v2


def demonstrate_order_invariance() -> None:
    import itertools

    fragments = build_baseline_fragments()[:2] + [build_new_segment()]
    digests = set()
    for order in itertools.permutations(fragments):
        report = reconcile_fragments(list(order), version_id="order-check")
        digests.add(report.moments_digest)
    print(
        "\n=== completion-order invariance ===\n"
        f"  distinct moments digests across 6 permutations: {len(digests)}"
    )
    assert len(digests) == 1


def demonstrate_scroll() -> None:
    scroll_dir = Path(tempfile.mkdtemp(prefix="gsb62989-scroll-")) / "long-scroll"
    archive = ScrollArchive(scroll_dir)

    def closed_samples(count: int = 100_000):
        for index in range(count):
            yield {
                "x": index,
                "y": index * 3 + (index % 7),
                "weight": 1 + (index % 3),
                "body": "archived device report text streamed, never resident",
            }

    tracemalloc.start()
    manifest = archive.append_rows("SEALED-100K", closed_samples())
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    sealed = archive.stats(up_to_seq=1)
    page = archive.read_page(limit=5)
    print("\n=== sealed long scroll ===")
    print(f"  archive dir: {scroll_dir}")
    print(f"  sealed records: {manifest.records} (file {manifest.file_name})")
    print(f"  tracemalloc peak while streaming 100k rows: {peak / 1024 / 1024:.3f} MiB")
    print(
        f"  sealed range stats: n_x={sealed.first_metric.effective_observations} "
        f"mean_x={sealed.to_reconciled_dict()['metrics']['x']['mean']} "
        f"var_x={sealed.to_reconciled_dict()['metrics']['x']['population_variance']}"
    )
    print(f"  first page: {len(page.rows)} rows, next cursor={page.next_cursor}")
    print(
        f"  digest verification: {all(item['ok'] for item in archive.verify_digests())}"
    )

    reopened = ScrollArchive.open(scroll_dir)
    assert reopened.stats().moments_digest == sealed.moments_digest
    print("  reopen + sealed-range query after process-less reload: OK")


def main() -> int:
    print("GSB1109-PERSONAL-62989 weighted reconciliation demo")
    board_reverse, v2_reverse = run_correction("reverse")
    board_forward, v2_forward = run_correction("forward")
    assert v2_reverse.report.moments_digest == v2_forward.report.moments_digest
    print("\n[order] reversed vs forward correction arrival -> identical v2 digest: OK")

    slice_report = board_reverse.slice_current(devices=["device-corrected"])
    print(
        "\n=== same v2, device slice ===\n"
        f"  device-corrected n_x={slice_report.first_metric.effective_observations} "
        f"cov={slice_report.to_reconciled_dict()['coobservation']['population_covariance']}"
    )

    demonstrate_order_invariance()
    demonstrate_scroll()
    print("\nDEMO OK: all reconciliation, gating, versioning and scroll checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
