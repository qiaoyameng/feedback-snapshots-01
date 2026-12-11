"""Command line interface for the measurement batch ledger.

Examples
--------
``python -m measure_batch story``
    Run the full GSB1109 recovery scenario and print the audit report.

``python -m measure_batch reopen-csv archive.csv``
    Parse a three-column archived CSV and reopen its original rows.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from .csv_archive import read_archive_csv
from .ledger import BatchLedger
from .scenario import build_story, run_story, verify_story


def _command_story(args: argparse.Namespace) -> int:
    if args.json:
        world = build_story()
        verify_story(world)
        print(json.dumps(world.facts, ensure_ascii=False, indent=2, default=str))  # noqa: T201
        return 0
    run_story(verbose=True)
    return 0


def _command_reopen_csv(args: argparse.Namespace) -> int:
    csv_path = Path(args.path)
    rows = read_archive_csv(csv_path)
    ledger = BatchLedger()
    entries = ledger.reopen_archive_csv(csv_path, batch_id=args.batch_id)
    payload = [
        {
            "csv_row": row.to_dict(),
            "entry": entry.to_dict(),
            "output": (
                ledger.issue_output(entry.entry_id).to_dict()
                if entry.conversion is not None
                else None
            ),
        }
        for row, entry in zip(rows, entries)
    ]
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))  # noqa: T201
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m measure_batch",
        description="Versioned measurement batch ledger with provenance and CSV archive reopen.",
    )
    subparsers = parser.add_subparsers(dest="command")

    story_parser = subparsers.add_parser(
        "story", help="run the canonical recovery scenario"
    )
    story_parser.add_argument(
        "--json", action="store_true", help="print scenario facts as JSON"
    )
    story_parser.set_defaults(func=_command_story)

    reopen_parser = subparsers.add_parser(
        "reopen-csv", help="reopen rows from a three-column archived CSV"
    )
    reopen_parser.add_argument("path", help="path to the archived CSV file")
    reopen_parser.add_argument(
        "--batch-id", default=None, help="optional batch identifier"
    )
    reopen_parser.set_defaults(func=_command_reopen_csv)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help(sys.stdout)
        return 0
    try:
        return args.func(args)
    except AssertionError as exc:  # scenario invariant failure
        print(f"SCENARIO CHECK FAILED: {exc}", file=sys.stderr)  # noqa: T201
        return 1
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)  # noqa: T201
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
