"""Workspace-level pytest bootstrap.

Ensures the repository root (this directory) is importable so that the
task deliverable ``inventory.py`` and the seeded ``html5lib`` package can
be imported regardless of the test invocation directory.
"""

import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
