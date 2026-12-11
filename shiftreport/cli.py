"""命令行入口：

- ``python run_demo.py`` / ``python -m shiftreport``：一键重建、出件、校验；
- ``python -m shiftreport verify [--db PATH]``：对已落库结果复跑全部校验；
- ``python -m shiftreport pending [--db PATH]``：读待核清单（含补签流水状态）；
- ``python -m shiftreport report <REPORT_ID> [--db PATH]``：重开指定旧报/新版。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Sequence

from . import scenario_data as sd
from .demo import run_demo
from .storage import DEFAULT_DB_PATH, OUTPUT_DIR, connect_db, fetch_all_pending, fetch_report_lines
from .verify import run_verification


async def _cmd_verify(db_path: Path, output_dir: Path | None) -> int:
    payload = await run_verification(db_path, output_dir)
    target = (output_dir or db_path.parent) / "verification.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"校验 {payload['passed']}/{payload['check_count']} 通过 -> {target}")
    for check in payload["checks"]:
        if not check["ok"]:
            print(f"  [FAIL] {check['name']}: expected={check['expected']} actual={check['actual']}")
    return 0 if payload["ok"] else 1


async def _cmd_pending(db_path: Path) -> int:
    db = await connect_db(db_path)
    try:
        rows = await fetch_all_pending(db)
    finally:
        await db.close()
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


async def _cmd_report(db_path: Path, report_id: str) -> int:
    db = await connect_db(db_path)
    try:
        meta = await (
            await db.execute("SELECT * FROM report_versions WHERE report_id=?", (report_id,))
        ).fetchone()
        if meta is None:
            print(f"未找到报表 {report_id}", file=sys.stderr)
            return 2
        lines = await fetch_report_lines(db, report_id)
    finally:
        await db.close()
    print(f"# {meta['report_id']} | {meta['title']} | kind={meta['kind']} | "
          f"caliber={meta['caliber_id']} | issued={meta['issued_at']}")
    print("工位,原班号,原事件号,件数,事件UTC,班窗ID,口径")
    for line in lines:
        print(",".join(str(x) for x in (
            line["station_code"], line["shift_no"], line["event_no"], line["qty"],
            line["utc_iso"], line["window_id"] or "", line["basis"],
        )))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="shiftreport",
        description="aiosqlite 可复算班报出件：旧报冻结、更正口径、DST 回拨与待核。",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("demo", help="重建场景、导出全部出件并运行校验（默认）")

    p_verify = sub.add_parser("verify", help="对已有数据库复跑校验电池")
    p_verify.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite 数据库路径")
    p_verify.add_argument("--out", default=str(OUTPUT_DIR), help="出件目录（用于 CSV 复读检查）")

    p_pending = sub.add_parser("pending", help="读取待核清单（含已解决流水）")
    p_pending.add_argument("--db", default=str(DEFAULT_DB_PATH))

    p_report = sub.add_parser("report", help="按报表 ID 重开旧报/新版明细")
    p_report.add_argument("report_id", help="如 R-AB-OLD / R-DST-OLD / R-C-NEW-FINAL")
    p_report.add_argument("--db", default=str(DEFAULT_DB_PATH))

    args = parser.parse_args(argv)

    if args.command in (None, "demo"):
        payload = asyncio.run(run_demo())
        return 0 if payload["ok"] else 1
    if args.command == "verify":
        out = Path(args.out) if args.out else None
        return asyncio.run(_cmd_verify(Path(args.db), out))
    if args.command == "pending":
        return asyncio.run(_cmd_pending(Path(args.db)))
    if args.command == "report":
        return asyncio.run(_cmd_report(Path(args.db), args.report_id))
    parser.error(f"未知命令: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
