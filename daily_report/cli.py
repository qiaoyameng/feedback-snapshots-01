"""Command line entry point: ``python -m daily_report <command>``.

Commands:
  scenario   Run the Chinese-brief narrative acceptance scenario (in-memory).
  bench      Run the 300k-segment incremental-vs-full benchmark.
  all        Run scenario then benchmark.

Examples:
  python -m daily_report scenario
  python -m daily_report bench --segments 300000
  python -m daily_report bench --backend mongo --uri mongodb://localhost:27017
"""

from __future__ import annotations

import argparse
import json
import sys

from .bench import format_benchmark_report, run_performance_benchmark
from .scenario import format_acceptance_report, run_narrative_acceptance


def _build_store(args: argparse.Namespace):
    backend = getattr(args, "backend", "memory")
    if backend == "memory":
        from .store import MemoryStore

        return MemoryStore(), "memory"
    if backend == "mongomock":
        try:
            import mongomock
        except ImportError as exc:  # pragma: no cover
            raise SystemExit("mongomock is required for --backend mongomock") from exc
        from .mongo_store import MongoStore

        client = mongomock.MongoClient()
        return MongoStore(client=client, db_name=args.db), "mongomock"
    if backend == "mongo":
        from .mongo_store import MongoStore

        store = MongoStore(uri=args.uri, db_name=args.db)
        store.ping()
        return store, "mongo"
    raise SystemExit(f"unknown backend {backend!r}")


def _cmd_scenario(_args: argparse.Namespace) -> int:
    report = run_narrative_acceptance()
    print(format_acceptance_report(report))
    if getattr(_args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def _cmd_bench(args: argparse.Namespace) -> int:
    store, backend = _build_store(args)
    try:
        result = run_performance_benchmark(
            store,
            segments=args.segments,
            days=args.days,
            devices=args.devices,
            backend=backend,
        )
    finally:
        close = getattr(store, "close", None)
        if callable(close) and backend == "mongo":
            close()
    print(format_benchmark_report(result))
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return (
        0
        if (
            result.ratio_below_one_tenth
            and result.cells_equal
            and result.affected_cell_added_ms == 35000
        )
        else 1
    )


def _cmd_all(args: argparse.Namespace) -> int:
    scenario_report = run_narrative_acceptance()
    print(format_acceptance_report(scenario_report))
    print()
    store, backend = _build_store(args)
    try:
        bench_result = run_performance_benchmark(
            store,
            segments=args.segments,
            days=args.days,
            devices=args.devices,
            backend=backend,
        )
    finally:
        close = getattr(store, "close", None)
        if callable(close) and backend == "mongo":
            close()
    print(format_benchmark_report(bench_result))
    ok = (
        scenario_report["ok"]
        and bench_result.ratio_below_one_tenth
        and bench_result.cells_equal
        and bench_result.affected_cell_added_ms == 35000
    )
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m daily_report",
        description="DST-safe versioned device daily coverage reports.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scenario = sub.add_parser("scenario", help="run narrative acceptance checks")
    p_scenario.add_argument("--json", action="store_true")
    p_scenario.set_defaults(func=_cmd_scenario)

    p_bench = sub.add_parser("bench", help="run scale + incremental equivalence bench")
    p_bench.add_argument("--segments", type=int, default=300_000)
    p_bench.add_argument("--days", type=int, default=30)
    p_bench.add_argument("--devices", type=int, default=10)
    p_bench.add_argument("--backend", choices=["memory", "mongomock", "mongo"], default="memory")
    p_bench.add_argument("--uri", default="mongodb://localhost:27017")
    p_bench.add_argument("--db", default="daily_report_bench")
    p_bench.add_argument("--json", action="store_true")
    p_bench.set_defaults(func=_cmd_bench)

    p_all = sub.add_parser("all", help="run scenario and bench")
    p_all.add_argument("--segments", type=int, default=300_000)
    p_all.add_argument("--days", type=int, default=30)
    p_all.add_argument("--devices", type=int, default=10)
    p_all.add_argument("--backend", choices=["memory", "mongomock", "mongo"], default="memory")
    p_all.add_argument("--uri", default="mongodb://localhost:27017")
    p_all.add_argument("--db", default="daily_report_bench")
    p_all.add_argument("--json", action="store_true")
    p_all.set_defaults(func=_cmd_all)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
