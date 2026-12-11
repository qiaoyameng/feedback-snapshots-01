"""Pytest bootstrap for the settlement feature checks.

Ensures the repository root is importable so the top-level compatibility
modules (``daily_settlement``, ``settlement``, ``pagination``, ...) resolve
when pytest is launched via its console entry point rather than
``python -m pytest``.
"""

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
