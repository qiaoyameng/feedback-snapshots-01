#!/usr/bin/env python3
"""GSB1109-PERSONAL-62969 解决方案入口（兼容约定式调用）。

用法：
    python solution.py                 # 构建全部工作簿/缓存/十万档基准
    python solution.py --skip-bench    # 仅构建案例与主册
    python solution.py --verify        # 构建后运行独立校验
    python solution.py --check-only    # 不构建，仅运行校验
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    if "--check-only" in sys.argv:
        return subprocess.call([sys.executable, str(ROOT / "verify_solution.py")])

    skip_bench = "--skip-bench" in sys.argv
    from gsb_signing.build import build_all

    summary = build_all(run_bench=not skip_bench)
    print(f"构建完成：{summary['output_root']}")
    if "--verify" in sys.argv:
        return subprocess.call([sys.executable, str(ROOT / "verify_solution.py")])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
