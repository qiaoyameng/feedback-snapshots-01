#!/usr/bin/env python3
"""GSB1109-PERSONAL-62969 一键构建入口。

用法：
    .venv/bin/python build_solution.py                # 构建全部案例 + 主册 + 十万资格基准
    .venv/bin/python build_solution.py --skip-bench  # 只构建小案例与主册（快速自检）
    python3 build_solution.py --skip-bench           # 系统 Python（含 xlsxwriter 源码即可）
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gsb_signing.build import build_all


def main() -> int:
    skip_bench = "--skip-bench" in sys.argv
    summary = build_all(run_bench=not skip_bench)
    print("\n=== 构建完成 ===")
    for release in summary["releases"]:
        rates = " ".join(f"{month['month']}:{month['rate_text']}/{month['status']}"
                         for month in release["months"])
        print(f"{release['dir']:<11} {release['status']:<15} {rates}")
    master_rates = " ".join(f"{month['month']}:{month['rate_text']}" for month in summary["master"]["months"])
    print(f"{'master':<11} {summary['master']['fingerprint'][:12]}  {master_rates}")
    if summary["bench_passed"] is not None:
        print(f"bench passed: {summary['bench_passed']}")
    print(f"报告索引: {Path(summary['output_root']) / 'reports' / 'build_summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
