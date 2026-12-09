#!/usr/bin/env python3
"""对单个部门切片执行局部复查：追加复查票并生成新发布 R4。

只写入新 release 的快照，R1/R2/R3 的物化摘要必须保持不变。
用法：
    .venv/bin/python workorder_diagnostic/bin/local_recheck.py
    .venv/bin/python workorder_diagnostic/bin/local_recheck.py --department D01 \
        --review-csv workorder_diagnostic/data/review/recheck_d01_20261210.csv
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_DIR))

from diag import core  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="D01 局部复查 -> 追加 R4 发布")
    parser.add_argument("--db", type=Path, default=core.DEFAULT_DB)
    parser.add_argument(
        "--review-csv",
        type=Path,
        default=core.REVIEW_DIR / "recheck_d01_20261210.csv",
    )
    parser.add_argument("--department", default="D01")
    args = parser.parse_args()

    if not args.db.exists():
        print(f"数据库不存在: {args.db}，请先运行 build_diagnostic.py", file=sys.stderr)
        return 2

    report = core.apply_recheck(
        args.db, args.review_csv, department_id=args.department
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    if not report["all_old_unchanged"]:
        print("警告：检测到旧版摘要变化！", file=sys.stderr)
        return 1
    print("\n局部复查完成：R1/R2/R3 摘要全部不变，仅新增 R4。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
