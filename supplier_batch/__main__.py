"""Command line entry point: ``python -m supplier_batch scenario``."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from .scenario_runner import render_audit_text, run_narrative


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="supplier_batch",
        description="Supplier batch import with durable receipts, reuse and version switching",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scenario = subparsers.add_parser(
        "scenario",
        help="Run the GSB1109-PERSONAL-62849 v1/v2 narrative and print the audit report",
    )
    scenario.add_argument(
        "--workdir",
        default=None,
        help="Directory for the SQLite database, archive and incoming files "
        "(default: a fresh temporary directory)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "scenario":
        workdir = args.workdir or tempfile.mkdtemp(prefix="supplier-batch-scenario-")
        result = run_narrative(Path(workdir))
        try:
            print(
                render_audit_text(
                    audit=result.audit,
                    checks=result.checks,
                    crash_caught=result.crash_caught,
                    db_path=result.paths.db_path,
                    archive_dir=result.paths.archive_dir,
                )
            )
        finally:
            result.close()
        return 0 if result.passed else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
