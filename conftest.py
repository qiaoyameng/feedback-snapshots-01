"""Pytest bootstrap: make the workspace root importable.

The domain package ``trial_ledger`` lives at the repository root alongside the
upstream ``databases`` package. This conftest keeps ``import trial_ledger``
working regardless of pytest's import-mode root selection.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
