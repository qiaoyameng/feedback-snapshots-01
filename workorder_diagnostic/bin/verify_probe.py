#!/usr/bin/env python3
"""独立验收探针：不依赖 pytest，直接对冻结的诊断库核对题面全部关键对照。

用法：
    .venv/bin/python workorder_diagnostic/bin/verify_probe.py
    python3 workorder_diagnostic/bin/verify_probe.py --db /path/to.db

退出码 0 表示全部检查通过；任一失败返回 1。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_DIR))

from diag import acceptance, core  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="工单时效诊断验收探针")
    parser.add_argument("--db", type=Path, default=core.DEFAULT_DB)
    parser.add_argument("--no-recheck", action="store_true",
                        help="跳过临时副本上的局部复查不变性检查")
    parser.add_argument("--no-shards", action="store_true",
                        help="跳过部门分片检查")
    args = parser.parse_args()

    if not args.db.exists():
        print(f"[FATAL] 数据库不存在: {args.db}\n请先运行: "
              f"python {PKG_DIR / 'bin' / 'build_diagnostic.py'}", file=sys.stderr)
        return 2

    shard_dir = None if args.no_shards else core.SHARD_DIR
    checks = acceptance.run_readonly_checks(args.db, shard_dir=shard_dir)
    if not args.no_recheck:
        checks.append(acceptance.run_recheck_immutability_check(args.db))

    passed = sum(1 for c in checks if c.passed)
    for check in checks:
        mark = "PASS" if check.passed else "FAIL"
        print(f"[{mark}] {check.check_id} {check.name}")
        print(f"       {check.detail}")
    print(f"\n汇总: {passed}/{len(checks)} 项通过")
    if passed != len(checks):
        print("存在失败项，请按上述定位检查。", file=sys.stderr)
        return 1
    print("全部关键对照成立：迟签、被排除在途、真正已结耗时可区分；旧版可重开且不可变。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
