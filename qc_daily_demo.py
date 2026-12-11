#!/usr/bin/env python3
"""质检日报场景便捷入口（GSB1109-PERSONAL-63124）。

等价于 ``.venv/bin/python -m qc_daily.cli``，例如：

    python qc_daily_demo.py run
    python qc_daily_demo.py verify
    python qc_daily_demo.py receipt QC-TRIAL-K-OLD-20261212-02
    python qc_daily_demo.py trial --format md
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from qc_daily.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
