"""允许以 ``python -m weekly_report`` 方式运行端到端流水线。

实际流水线实现位于仓库根目录的 ``build_weekly_report.py``，
文档推荐入口仍是 ``.venv/bin/python build_weekly_report.py``。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from build_weekly_report import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
