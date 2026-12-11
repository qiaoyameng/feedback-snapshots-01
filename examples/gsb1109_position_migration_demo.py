#!/usr/bin/env python3
"""Run the GSB1109-PERSONAL-63112 warehouse position migration scenario.

Usage::

    .venv/bin/python examples/gsb1109_position_migration_demo.py [--state PATH]

The script executes every clause of the migration narrative and prints a
pass/fail check list plus the final queryable ledger report.  It exits with
status 1 if any invariant check fails.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from position_migration.scenario import run_narrative  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state",
        default=None,
        help="JSON state file for restart persistence (default: a temp file)",
    )
    args = parser.parse_args()

    result = run_narrative(args.state)
    print(result.report_text())
    if result.state_path:
        print(f"\npersisted state: {result.state_path}")
    print(f"restart reopen count: {result.reopen_count}")
    return 0 if result.all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
