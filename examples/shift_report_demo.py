#!/usr/bin/env python3
"""独立运行班次 Gauge 对账叙事演示。

用法::

    .venv/bin/python examples/shift_report_demo.py [演示版本库目录]

不带参数时写入仓库根目录下的 ``gauge_report_demo_store/``。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from gauge_shift.demo import run_demo  # noqa: E402


if __name__ == "__main__":
    store_root = sys.argv[1] if len(sys.argv) > 1 else str(REPO_ROOT / "gauge_report_demo_store")
    run_demo(store_root)
