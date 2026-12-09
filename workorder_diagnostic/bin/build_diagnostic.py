#!/usr/bin/env python3
"""从 data/source/*.csv 幂等重建 Datasette 诊断库与部门分片。

用法：
    .venv/bin/python workorder_diagnostic/bin/build_diagnostic.py
    python3 workorder_diagnostic/bin/build_diagnostic.py            # 仅需标准库
"""

from __future__ import annotations

import sys
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_DIR))

from diag import core  # noqa: E402


def main() -> int:
    report = core.build_all()
    print("== 工单时效诊断库构建完成 ==")
    print(f"主库: {core.DEFAULT_DB}")
    print(f"源数据摘要: {report['source_digest'][:16]}")
    for rel in report["releases"]:
        print(
            f"  {rel['release_id']}: orders={rel['order_rows']} "
            f"segments={rel['segment_rows']} usage={rel['usage_rows']} "
            f"digest={rel['snapshot_digest'][:12]}"
        )
    for shard in report["shards"]:
        print(f"分片: {shard['department_id']} -> {shard['db_path']}")
    print("\n下一步：")
    print("  自检:   python workorder_diagnostic/bin/verify_probe.py")
    print("  启动:   bash workorder_diagnostic/bin/serve.sh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
