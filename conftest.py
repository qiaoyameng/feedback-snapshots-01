"""Pytest bootstrap for the workspace.

The project uses a ``src`` layout and the local virtualenv already exposes
``src`` through the cattrs editable install.  This conftest additionally makes
the task package importable when pytest is launched with another interpreter
or from a different working directory.
"""

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
