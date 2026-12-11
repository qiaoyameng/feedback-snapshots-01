#!/usr/bin/env python3
"""Run the GSB1109-PERSONAL-63106 narrative scenario and emit numbered traces.

Examples
--------
Run in a fresh temporary directory (traces under /tmp/gsb63106-demo.*/out)::

    .venv/bin/python scripts/gsb63106_scenario.py

Build the canonical workspace database and traces::

    .venv/bin/python scripts/gsb63106_scenario.py \
        --db trial_ledger.db --out /tmp/gsb63106-traces
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from trial_ledger.scenario import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
