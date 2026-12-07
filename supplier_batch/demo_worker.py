"""Subprocess workers for the real crash/restart example.

Phase 1 processes v1 blocks A and B and then terminates the process with
``os._exit(86)`` immediately after B's commit, before any success
acknowledgement is returned - a real process-level "committed but the outer
layer never received success" crash. The example driver swaps the file at the
same path to v2 while the worker is dead, then phase 2 runs in a fresh process
and executes restart reconciliation plus the v2 choreography.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import scenario_data as data
from .importer import SupplierBatchImporter
from .scenario_runner import (
    NarrativePaths,
    prepare_workdir,
    render_audit_text,
    run_phase2,
)

CRASH_EXIT_CODE = 86


def paths_for(workdir: str | Path) -> NarrativePaths:
    workdir = Path(workdir)
    return NarrativePaths(
        workdir=workdir,
        db_path=workdir / "state" / "supplier.db",
        archive_dir=workdir / "archive",
        incoming_path=workdir / "incoming" / data.PATH_BASENAME,
        v1_archive_path=(
            workdir / "archive" / "originals" / data.FILE_ID / "v1" / data.PATH_BASENAME
        ),
    )


def phase1(workdir: str | Path) -> int:
    paths = prepare_workdir(workdir)
    importer = SupplierBatchImporter(paths.db_path, paths.archive_dir)
    try:
        bundle = importer.register_file(paths.incoming_path)
        importer.process_block(
            data.FILE_ID,
            "v1",
            "A",
            rows=bundle.block("A").rows,
            digest=bundle.block("A").digest,
        )
        # B's business rows and receipt commit inside process_block's atomic
        # block. The process is killed at the ack boundary right after.
        importer.process_block(
            data.FILE_ID,
            "v1",
            "B",
            rows=bundle.block("B").rows,
            digest=bundle.block("B").digest,
        )
        importer.close()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(CRASH_EXIT_CODE)
    return 0


def phase2(workdir: str | Path) -> int:
    paths = paths_for(workdir)
    outcome = run_phase2(paths)
    try:
        print(
            render_audit_text(
                audit=outcome.audit,
                checks=outcome.checks,
                crash_caught=True,
                db_path=paths.db_path,
                archive_dir=paths.archive_dir,
            )
        )
        print(f"PHASE2_RESULT={'PASS' if outcome.passed else 'FAIL'}")
        return 0 if outcome.passed else 1
    finally:
        outcome.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="supplier_batch.demo_worker")
    parser.add_argument("phase", choices=["phase1", "phase2"])
    parser.add_argument("--workdir", required=True)
    args = parser.parse_args(argv)
    if args.phase == "phase1":
        return phase1(args.workdir)
    return phase2(args.workdir)


if __name__ == "__main__":
    sys.exit(main())
