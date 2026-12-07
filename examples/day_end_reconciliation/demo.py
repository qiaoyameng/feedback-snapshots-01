"""Run a two-partition day-end batch and emit three reconciliation views.

Run from the repository root:

    .venv/bin/python examples/day_end_reconciliation/demo.py

The demo uses a child process for both the interrupted run and the recovery,
so nothing about progress is remembered in process memory.  Partition A
commits in its own WAL database and the child exits before partition B starts.
The recovery process may only reuse A's recorded success; B still has to load.

Each view contains the manifest, actual rows, success ledger entries, the
per-partition SQL view and the delivery gate for the same batch.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys

try:
    from .reconcile import (
        DATA_TABLE,
        LEDGER_TABLE,
        MANIFEST_TABLE,
        VIEW_TABLE,
        PartitionSpec,
        ProcessInterrupted,
        delivery_summary,
        open_partition,
        record_manifest,
        report_partition,
        reusable_successes,
        rows_for_partition,
        row_signature,
        run_partitions,
        utc_now,
        write_view,
    )
except ImportError:  # Running this file directly as a script
    from reconcile import (
        DATA_TABLE,
        LEDGER_TABLE,
        MANIFEST_TABLE,
        VIEW_TABLE,
        PartitionSpec,
        ProcessInterrupted,
        delivery_summary,
        open_partition,
        record_manifest,
        report_partition,
        reusable_successes,
        rows_for_partition,
        row_signature,
        run_partitions,
        utc_now,
        write_view,
    )

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_WORKDIR = HERE / "build" / "day-end"
DEFAULT_VIEWS = HERE / "views"
BATCH_ID = "2026-12-07-day-end"
PARTITION_ROWS = {"a": 3, "b": 2}


def close_partitions(partitions) -> None:
    for _spec, db in partitions:
        db.close()


def partitions_for(workdir: pathlib.Path) -> list[tuple[PartitionSpec, object]]:
    open_parts = []
    for part, rows in PARTITION_ROWS.items():
        path = workdir / f"partition_{part}.db"
        db = open_partition(path)
        open_parts.append((PartitionSpec(part, path, rows), db))
    return open_parts


def prepare(workdir: pathlib.Path) -> None:
    partitions = partitions_for(workdir)
    try:
        for spec, db in partitions:
            record_manifest(
                db,
                BATCH_ID,
                spec.name,
                spec.rows,
                row_signature(rows_for_partition(BATCH_ID, spec.name, spec.rows)),
            )
    finally:
        close_partitions(partitions)


def phase_snapshot(
    workdir: pathlib.Path,
    phase: str,
    expected_parts: list[str],
    recovery: dict[str, object] | None = None,
) -> dict[str, object]:
    partitions = partitions_for(workdir)
    try:
        parts = []
        for spec, db in partitions:
            report = report_partition(db, BATCH_ID, spec.name)
            parts.append(
                {
                    "part": spec.name,
                    "path": spec.path.name,
                    "journal_mode": db.journal_mode,
                    "expected_rows": report.expected_rows,
                    "actual_rows": report.actual_rows,
                    "status": report.status,
                    "reusable_success": report.success_batch_id,
                    "actual_signature": report.actual_signature,
                    "manifest": list(
                        db[MANIFEST_TABLE].rows_where(
                            "batch_id = ? AND part = ?", [BATCH_ID, spec.name]
                        )
                    ),
                    "successes": list(
                        db[LEDGER_TABLE].rows_where(
                            "batch_id = ? AND part = ?", [BATCH_ID, spec.name]
                        )
                    ),
                    "rows": list(
                        db[DATA_TABLE].rows_where(
                            "batch_id = ? AND part = ?",
                            [BATCH_ID, spec.name],
                            order_by="row_id",
                        )
                    ),
                    "sql_view": list(
                        db[VIEW_TABLE].rows_where(
                            "batch_id = ? AND part = ?", [BATCH_ID, spec.name]
                        )
                    ),
                }
            )
        data: dict[str, object] = {
            "phase": phase,
            "batch_id": BATCH_ID,
            "generated_at": utc_now(),
            "parts": parts,
            "delivery": delivery_summary(BATCH_ID, partitions, expected_parts),
        }
        if recovery is not None:
            data["recovery"] = recovery
        return data
    finally:
        close_partitions(partitions)


def child(phase: str, workdir: pathlib.Path) -> int:
    if phase == "abort":
        partitions = partitions_for(workdir)
        try:
            run_partitions(BATCH_ID, partitions, abort_after="a")
        except ProcessInterrupted:
            # Hard exit with no cleanup, simulating a killed worker. Partition
            # A was already committed in WAL; partition B was never touched.
            os._exit(99)
        finally:
            close_partitions(partitions)
    partitions = partitions_for(workdir)
    try:
        run_partitions(BATCH_ID, partitions)
    finally:
        close_partitions(partitions)
    return 0


def spawn_child(phase: str, workdir: pathlib.Path) -> int:
    result = subprocess.run(
        [
            sys.executable,
            str(pathlib.Path(__file__).resolve()),
            "--child",
            phase,
            "--workdir",
            str(workdir),
        ],
        check=False,
        env={**os.environ, "PYTHONPATH": str(HERE)},
    )
    return result.returncode


def render_summary(view: dict[str, object]) -> str:
    lines = [f"phase: {view['phase']}", f"batch: {view['batch_id']}", ""]
    lines.append(f"{'part':<6}{'expected':>8}{'actual':>8}  {'status':<8} success")
    for part in view["parts"]:
        lines.append(
            "{:<6}{:>8}{:>8}  {:<8} {}".format(
                part["part"],
                part["expected_rows"],
                part["actual_rows"],
                part["status"],
                part["reusable_success"] or "-",
            )
        )
    delivery = view["delivery"]
    lines.append("")
    lines.append(f"delivery ready: {delivery['ready']}")
    for blocker in delivery["blockers"]:
        lines.append(f"  blocker: {blocker}")
    if view.get("recovery"):
        rec = view["recovery"]
        lines.append(
            "recovery reused: {}".format(", ".join(rec["reused"]) or "(none)")
        )
        lines.append(
            "recovery loaded: {}".format(", ".join(rec["loaded"]) or "(none)")
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", type=pathlib.Path, default=DEFAULT_WORKDIR)
    parser.add_argument("--views", type=pathlib.Path, default=DEFAULT_VIEWS)
    parser.add_argument("--child", choices=("abort", "resume"))
    args = parser.parse_args()

    workdir = args.workdir.resolve()
    if args.child:
        return child(args.child, workdir)

    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True)
    args.views.mkdir(parents=True, exist_ok=True)
    for stale in args.views.glob("*"):
        stale.unlink()

    prepare(workdir)
    expected_parts = list(PARTITION_ROWS)
    start = phase_snapshot(workdir, "01-start", expected_parts)

    abort_exit = spawn_child("abort", workdir)
    interrupted = phase_snapshot(workdir, "02-interrupted", expected_parts)

    before = partitions_for(workdir)
    try:
        reusable_before = reusable_successes(BATCH_ID, before)
    finally:
        close_partitions(before)
    resume_exit = spawn_child("resume", workdir)
    completed = phase_snapshot(
        workdir,
        "03-completed",
        expected_parts,
        recovery={
            "child_exit_codes": {"abort": abort_exit, "resume": resume_exit},
            "reused": sorted(reusable_before),
            "loaded": [
                part
                for part in expected_parts
                if part not in reusable_before
            ],
        },
    )

    outputs = {
        "01-start": start,
        "02-interrupted": interrupted,
        "03-completed": completed,
    }
    for name, view in outputs.items():
        write_view(args.views / f"{name}.json", view)
        (args.views / f"{name}.txt").write_text(render_summary(view))

    print(render_summary(start), end="")
    print(render_summary(interrupted), end="")
    print(render_summary(completed), end="")

    assert start["delivery"]["ready"] is False
    assert interrupted["delivery"]["ready"] is False
    assert reusable_before == {"a": f"{BATCH_ID}:a"}
    assert interrupted["parts"][0]["actual_rows"] == 3
    assert interrupted["parts"][1]["actual_rows"] == 0
    assert completed["delivery"]["ready"] is True
    assert completed["recovery"]["reused"] == ["a"]
    assert completed["recovery"]["loaded"] == ["b"]
    assert resume_exit == 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
