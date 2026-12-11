#!/usr/bin/env python3
"""Local regression entry for the GSB1109-PERSONAL-63101 settlement reports.

Runs the full two-exit acceptance regression against a real SQLite database
through ``databases`` + ``aiosqlite`` and writes the old scalar output and the
new structured settlement receipts as separate artifacts.

Examples
--------
Run the complete regression (temporary workdir is retained and printed)::

    .venv/bin/python scripts/run_settlement_regression.py

Use a fixed workdir and a machine-readable result::

    .venv/bin/python scripts/run_settlement_regression.py \
        --workdir .regression-workdir --json .regression-workdir/result.json

Emit only one exit's artifact from a seeded world::

    .venv/bin/python scripts/run_settlement_regression.py --emit-only scalar
    .venv/bin/python scripts/run_settlement_regression.py --emit-only structured
"""

from __future__ import annotations

import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from settlement_reports.runner import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
