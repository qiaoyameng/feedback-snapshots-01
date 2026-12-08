"""Test path setup so the sample runs without installation."""

import sys
from pathlib import Path

SAMPLE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SAMPLE_ROOT))
