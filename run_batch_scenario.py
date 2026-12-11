#!/usr/bin/env python3
"""One-command entry for the versioned batch A/B scenario.

Runs the canonical timeline (A v1 [3,4] -> correction v2 [3,5] -> stale v1
pass blocked -> B publishes first -> v2 reconciles at 8 -> A-v2 switches)
and then reopens the SQLite file in a fresh process for two read rounds.

Usage:
    .venv/bin/python run_batch_scenario.py [--db PATH]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from batch_workflow.__main__ import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["demo", *sys.argv[1:]]))
