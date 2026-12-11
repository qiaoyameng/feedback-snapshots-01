"""本地入口：python -m resume_demo <command>。

子命令：
  demo                复现掉线—跨连接变更—重开接续全流程并跑断言
  facts               查询各区当前事实
  reports             列出全部发布版/接续版
  report RUN          重开查询某一轮报表
  watermarks          查询各区后续从哪个事件序号接
  receipts            列出全部回执（下游按号重查的台账）
  receipt NO          按唯一回执号重查一笔
  history ITEM        重开查询某项的全部历史版本（如 A=4 与 A=7）
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Sequence

from .engine import (
    DEFAULT_DB_PATH,
    build_continuity_report,
    get_facts,
    get_history,
    get_receipt,
    get_report,
    get_watermarks,
    list_receipts,
    list_reports,
    open_db,
)
from .scenario import run_scenario


def _print_report(report) -> None:
    print(
        f"run={report.run_id} kind={report.kind} parent={report.parent_run} "
        f"readable={report.readable} note={report.note}"
    )
    for line in report.lines:
        state = "active" if line.active else "inactive"
        print(
            f"  {line.item_id:>3} {line.region:<5} qty={line.qty:<2} "
            f"event=E{line.fact_event_seq:<2} {line.line_kind:<10} "
            f"{state:<8} receipt={line.receipt_no}"
        )
    print(f"  totals(active only)={report.totals}")


async def _main_async(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m resume_demo")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="SQLite 库路径")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help="SQLite 库路径（也可放在子命令前）",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", parents=[common], help="复现完整场景并断言")
    sub.add_parser("facts", parents=[common], help="查询当前事实")
    sub.add_parser("reports", parents=[common], help="列出全部报表轮次")
    p_report = sub.add_parser("report", parents=[common], help="重开查询某一轮报表")
    p_report.add_argument("run_id")
    sub.add_parser("watermarks", parents=[common], help="查询各区检查点")
    sub.add_parser("receipts", parents=[common], help="列出全部回执")
    p_receipt = sub.add_parser("receipt", parents=[common], help="按回执号重查")
    p_receipt.add_argument("receipt_no")
    p_history = sub.add_parser(
        "history", parents=[common], help="查询某项历史版本"
    )
    p_history.add_argument("item_id")
    p_build = sub.add_parser(
        "build", parents=[common], help="对已有库手动构建一轮接续版"
    )
    p_build.add_argument("parent_run")
    p_build.add_argument("new_run")
    p_build.add_argument("--readable", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "demo":
        await run_scenario(args.db)
        return 0

    db = await open_db(args.db)
    try:
        if args.command == "facts":
            facts = await get_facts(db)
            if not facts:
                print("(empty)")
            for item_id, (region, qty) in facts.items():
                print(f"  {item_id}: region={region} qty={qty}")
        elif args.command == "reports":
            for report in await list_reports(db):
                _print_report(report)
        elif args.command == "report":
            _print_report(await get_report(db, args.run_id))
        elif args.command == "watermarks":
            for region, seq in (await get_watermarks(db)).items():
                print(f"  {region}: next scan after event_seq={seq}")
        elif args.command == "receipts":
            for receipt in await list_receipts(db):
                print(
                    f"  {receipt.receipt_no} item={receipt.item_id} "
                    f"region={receipt.region} qty={receipt.qty} "
                    f"event=E{receipt.fact_event_seq} "
                    f"run={receipt.run_id} status={receipt.status}"
                )
        elif args.command == "receipt":
            receipt = await get_receipt(db, args.receipt_no)
            print(
                f"  {receipt.receipt_no} item={receipt.item_id} "
                f"region={receipt.region} qty={receipt.qty} "
                f"event=E{receipt.fact_event_seq} "
                f"run={receipt.run_id} status={receipt.status}"
            )
        elif args.command == "history":
            rows = await get_history(db, args.item_id)
            if not rows:
                print("(no history)")
            for row in rows:
                print(
                    f"  event=E{row['source_event_seq']} "
                    f"region={row['region']} qty={row['qty']} "
                    f"run={row['published_run']} status={row['carry_status']} "
                    f"superseded_by={row['superseded_by_event']}"
                )
        elif args.command == "build":
            report = await build_continuity_report(
                db, args.parent_run, args.new_run, readable=args.readable
            )
            _print_report(report)
    finally:
        await db.close()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_main_async(_default_argv())))


def _default_argv() -> Sequence[str]:
    import sys

    return sys.argv[1:]


if __name__ == "__main__":
    main()
