#!/usr/bin/env python3
"""Build and verify the GSB1109-PERSONAL-62978 duty dashboard workbooks.

Run from the repository root (or anywhere; paths resolve relative to this
file) with the project interpreter, e.g.:

    .venv/bin/python build_duty_dashboard.py
    python3 build_duty_dashboard.py

The script uses only the in-repo XlsxWriter package plus the Python standard
library.  It writes the two frozen versions (V1 before correction, V2 after
correction), the keyed robustness workbook plus an alternate-layout rebuild,
the canonical SQLite store, the incremental-correction manifest and the
acceptance report under ``output/``.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from duty_dashboard.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
