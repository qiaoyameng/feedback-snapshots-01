#!/usr/bin/env python3
"""班报出件一键复算入口。

用法：
    .venv/bin/python run_demo.py          # 用仓库自带 venv（Python 3.12 + 本地 aiosqlite）
    python3 run_demo.py                   # 系统 Python（需已安装 aiosqlite）
    python3 run_demo.py verify            # 只对已生成的 output/shift_report.db 复跑校验
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from shiftreport.cli import main  # noqa: E402
from shiftreport.storage import DEFAULT_DB_PATH, OUTPUT_DIR  # noqa: E402
from shiftreport.verify import run_verification  # noqa: E402


def _verify_only() -> int:
    payload = asyncio.run(run_verification(DEFAULT_DB_PATH, OUTPUT_DIR))
    target = OUTPUT_DIR / "verification.json"
    import json
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"校验 {payload['passed']}/{payload['check_count']} 通过 -> {target}")
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "verify":
        raise SystemExit(_verify_only())
    raise SystemExit(main(sys.argv[1:]))
