"""Command line entry point for the store-pilot toolkit.

Works as ``python -m datasette.store_pilot.cli ...`` and, via the top-level
``store_pilot`` shim / installed ``store-pilot`` script, as
``store-pilot ...``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import analyze_window
from .perf import run_check
from .seed import build_demo_database, build_perf_database
from .storage import (
    init_pilot_db,
    iter_csv_observation_rows,
    resend_all_observations,
    update_district,
)


def _print_json(payload) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")


def _human_summary(result: dict) -> str:
    version = result["version"]["version_id"]
    window = result["window"]["window_id"]
    counts = result["counts"]
    rando = result["original_analysis"]["randomization"]
    legacy = result["original_analysis"]["legacy_independent_draw"]
    lines = [
        f"门店试点主结果  version={version} window={window}",
        f"  配对总数 {counts['pairs_total']}，参与 {counts['pairs_participating']}，"
        f"未齐备 {counts['pairs_excluded']}，抽签票 {counts['tickets_in_scope']}",
        f"  实测等权配对差值 T = {result['original_analysis']['observed_statistic']:.6f}",
        f"  抽签票双侧随机化 p = {rando['two_sided_p_value']:.6f} "
        f"（极端分配 {rando['extreme_allocation_count']}/{rando['allocation_count']}，"
        f"同票联合换向）",
        f"  旧独立抽签算法 p = {legacy['two_sided_p_value']:.6f}（报偏，仅作对照）",
        f"  实际交叉实施均值差 = {result['actual_execution']['mean_pair_diff']}",
    ]
    for item in result["excluded_pairs"]:
        exclusion = item["exclusion"] or {}
        lines.append(
            f"  排除 {item['pair_id']}（{item['district_name']} / {item['ticket_id']}）："
            f"[{exclusion.get('code')}] {exclusion.get('reason')}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="store-pilot",
        description="门店试点配对随机化分析、增量更新与性能基准工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_parser = sub.add_parser("init", help="创建试点数据库表结构")
    init_parser.add_argument("db")

    demo_parser = sub.add_parser("demo", help="生成叙述场景演示库并落盘全部分析结果")
    demo_parser.add_argument("db")
    demo_parser.add_argument("--no-persist", action="store_true")

    perf_db_parser = sub.add_parser("perf-db", help="生成 12 万行性能基准库")
    perf_db_parser.add_argument("db")
    perf_db_parser.add_argument("--rows", type=int, default=120_000)

    analyze_parser = sub.add_parser("analyze", help="计算并输出某版本/观察窗主结果")
    analyze_parser.add_argument("db")
    analyze_parser.add_argument("--window", "-w", default=None)
    analyze_parser.add_argument("--version", "-v", default=None)
    analyze_parser.add_argument("--persist", action="store_true")
    analyze_parser.add_argument("--json", action="store_true", help="输出完整 JSON")

    update_parser = sub.add_parser(
        "update-district", help="只更新一个商圈（流式增量，内存有界）"
    )
    update_parser.add_argument("db")
    update_parser.add_argument("district")
    update_parser.add_argument("--window", default=None)
    update_parser.add_argument("--rows-file", help="CSV 观测行文件（列见 iter_csv_observation_rows）")
    update_parser.add_argument("--batch-size", type=int, default=4000)

    resend_parser = sub.add_parser("resend", help="同档全部重发（全量基线）")
    resend_parser.add_argument("db")
    resend_parser.add_argument("--rows-file", required=True)
    resend_parser.add_argument("--batch-size", type=int, default=4000)

    perf_check_parser = sub.add_parser("perf-check", help="运行 12 万行端到端阈值校验")
    perf_check_parser.add_argument("--rows", type=int, default=120_000)
    perf_check_parser.add_argument("--district", default="D01")
    perf_check_parser.add_argument("--db", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        init_pilot_db(args.db)
        print(f"initialized {args.db}")
        return 0

    if args.command == "demo":
        path = build_demo_database(args.db, persist_runs=not args.no_persist)
        print(f"demo database written: {path}")
        return 0

    if args.command == "perf-db":
        path = build_perf_database(args.db, n_rows=args.rows)
        print(f"perf database written: {path} ({args.rows} rows)")
        return 0

    if args.command == "analyze":
        result = analyze_window(
            args.db, args.window, args.version, persist=args.persist
        )
        if args.json:
            _print_json(result)
        else:
            print(_human_summary(result))
        return 0

    if args.command == "update-district":
        if args.rows_file:
            with Path(args.rows_file).open("r", encoding="utf-8", newline="") as handle:
                report = update_district(
                    args.db,
                    args.district,
                    observations=iter_csv_observation_rows(handle),
                    window_id=args.window,
                    batch_size=args.batch_size,
                )
        else:
            report = update_district(
                args.db,
                args.district,
                window_id=args.window,
                batch_size=args.batch_size,
            )
        _print_json(report.to_dict())
        return 0

    if args.command == "resend":
        with Path(args.rows_file).open("r", encoding="utf-8", newline="") as handle:
            report = resend_all_observations(
                args.db,
                iter_csv_observation_rows(handle),
                batch_size=args.batch_size,
            )
        _print_json(report.to_dict())
        return 0

    if args.command == "perf-check":
        report = run_check(
            n_rows=args.rows, district=args.district, db_path=args.db
        )
        return 0 if report["checks_passed"] else 1

    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
