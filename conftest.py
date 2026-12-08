"""Pytest configuration: make the workspace root importable.

The deliverable package ``siteintake`` lives at the repository root next to
``verify.py``; the upstream SDK package is installed editable from ``src``.
This conftest keeps ``import siteintake`` working regardless of pytest's
import mode or the test file location.
"""

import sys
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))
