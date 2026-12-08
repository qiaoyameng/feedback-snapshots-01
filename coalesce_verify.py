#!/usr/bin/env python3
"""Command-line entry point for the Alembic/SQLite coalescing verification.

Runs the full observable equivalence suite and writes a JSON report::

    .venv/bin/python coalesce_verify.py                 # full 1,000,000-row run
    .venv/bin/python coalesce_verify.py --no-benchmark  # functional cases only
    .venv/bin/python coalesce_verify.py --rows 50000   # smaller scale check

The exit code is 0 only when every acceptance check passes.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from migration_coalescer.verify import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
