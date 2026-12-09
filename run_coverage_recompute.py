#!/usr/bin/env python3
"""仓库根目录便捷入口：``python run_coverage_recompute.py [options]``。

等价于 ``python -m coverage_recompute.cli``，但会把仓库根目录加入
``sys.path``，便于从任意工作目录直接调用。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coverage_recompute.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
