"""Run the deterministic end-to-end story scenario.

Usage: ``python -m catalog_dispatch`` (equivalent to ``python scenario_demo.py``
from the repository root).
"""

import os
import runpy
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

runpy.run_path(os.path.join(_ROOT, "scenario_demo.py"), run_name="__main__")
