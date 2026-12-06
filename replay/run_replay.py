#!/usr/bin/env python3
"""Entry point for the GSB1109-PERSONAL-62813 offline region replay.

From the repository root:
    .venv/bin/python replay/run_replay.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPLAY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(REPLAY_DIR))

from region_replay.replay import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
