"""End-to-end incremental-update benchmark for the 120k-row scale.

Modes:

* ``setup``  build a scale database with schema, trial design and 120k rows;
* ``full``   worker: full resend of every observation row + all aggregates;
* ``incr``   worker: replace/resend one business district only + its aggregates;
* ``check``  run setup plus both workers as separate processes, compare elapsed
             time (incremental must be under half of full) and peak RSS of the
             incremental worker (new peak must stay within 96 MiB).

Worker processes report JSON on stdout; the parent interprets the thresholds so
the measurement is not inflated by the parent interpreter or other tests.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import subprocess
import sys
import tempfile
import time

from .seed import _perf_observation_stream, build_perf_database
from .storage import connect_pilot_db, refresh_store_aggregates, update_district

TIME_RATIO_LIMIT = 0.5
PEAK_RSS_LIMIT_MIB = 96


def peak_rss_mib() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    raw = usage.ru_maxrss
    if sys.platform == "darwin":
        return raw / (1024.0 * 1024.0)  # macOS reports bytes
    return raw / 1024.0  # Linux reports KiB


def _worker_full(db_path: str, n_rows: int) -> dict:
    started = time.perf_counter()
    conn = connect_pilot_db(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM pilot_observations")
            from .storage import insert_observation_rows

            written = insert_observation_rows(
                conn,
                _perf_observation_stream(total_rows=n_rows),
                batch_size=8000,
            )
            agg = refresh_store_aggregates(conn)
    finally:
        conn.close()
    elapsed = time.perf_counter() - started
    return {
        "mode": "full_resend",
        "rows_written": written,
        "aggregates_refreshed": agg,
        "elapsed_seconds": elapsed,
        "peak_rss_mib": peak_rss_mib(),
    }


def _worker_incremental(db_path: str, district_id: str, n_rows: int) -> dict:
    started = time.perf_counter()

    def district_stream():
        for row in _perf_observation_stream(total_rows=n_rows):
            if row[1] == district_id:
                yield row

    report = update_district(
        db_path,
        district_id,
        observations=district_stream(),
        batch_size=8000,
    )
    elapsed = time.perf_counter() - started
    return {
        "mode": "district_incremental",
        "scope": district_id,
        "rows_written": report.rows_written,
        "aggregates_refreshed": report.aggregates_refreshed,
        "elapsed_seconds": elapsed,
        "peak_rss_mib": peak_rss_mib(),
    }


def _run_worker(mode: str, db_path: str, n_rows: int, district: str) -> dict:
    cmd = [
        sys.executable,
        "-m",
        "datasette.store_pilot.perf",
        "worker",
        "--mode",
        mode,
        "--db",
        db_path,
        "--rows",
        str(n_rows),
        "--district",
        district,
    ]
    env = dict(os.environ)
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"perf worker {mode} failed:\n{proc.stderr}")
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    return json.loads(lines[-1])


def run_check(
    *,
    n_rows: int = 120_000,
    district: str = "D01",
    db_path: str | None = None,
    verbose: bool = True,
) -> dict:
    owns_db = db_path is None
    if db_path is None:
        tmp = tempfile.NamedTemporaryFile(prefix="store_pilot_perf_", suffix=".db", delete=False)
        tmp.close()
        db_path = tmp.name
    try:
        setup_started = time.perf_counter()
        build_perf_database(db_path, n_rows=n_rows)
        setup_seconds = time.perf_counter() - setup_started

        full = _run_worker("full", db_path, n_rows, district)
        incremental = _run_worker("incremental", db_path, n_rows, district)

        ratio = incremental["elapsed_seconds"] / full["elapsed_seconds"] if full["elapsed_seconds"] else float("inf")
        memory_ok = incremental["peak_rss_mib"] <= PEAK_RSS_LIMIT_MIB
        time_ok = ratio < TIME_RATIO_LIMIT
        report = {
            "n_rows": n_rows,
            "district": district,
            "setup_seconds": round(setup_seconds, 3),
            "full_resend": full,
            "incremental": incremental,
            "time_ratio_incremental_over_full": round(ratio, 4),
            "time_threshold": TIME_RATIO_LIMIT,
            "time_ok": time_ok,
            "incremental_peak_rss_mib": round(incremental["peak_rss_mib"], 2),
            "peak_rss_limit_mib": PEAK_RSS_LIMIT_MIB,
            "memory_ok": memory_ok,
            "checks_passed": time_ok and memory_ok,
        }
        if verbose:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            print(
                f"\n时间比 {ratio:.3f}（要求 < {TIME_RATIO_LIMIT}）→ "
                f"{'PASS' if time_ok else 'FAIL'}；"
                f"增量峰值 RSS {incremental['peak_rss_mib']:.1f} MiB"
                f"（上限 {PEAK_RSS_LIMIT_MIB}）→ {'PASS' if memory_ok else 'FAIL'}"
            )
        return report
    finally:
        if owns_db and os.path.exists(db_path):
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(db_path + suffix)
                except OSError:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Store-pilot incremental update benchmark")
    sub = parser.add_subparsers(dest="command")

    check_parser = sub.add_parser("check", help="Run full threshold benchmark")
    check_parser.add_argument("--rows", type=int, default=120_000)
    check_parser.add_argument("--district", default="D01")
    check_parser.add_argument("--db", default=None)

    setup_parser = sub.add_parser("setup", help="Build a scale database")
    setup_parser.add_argument("--db", required=True)
    setup_parser.add_argument("--rows", type=int, default=120_000)

    worker_parser = sub.add_parser("worker", help=argparse.SUPPRESS)
    worker_parser.add_argument("--mode", choices=("full", "incremental"), required=True)
    worker_parser.add_argument("--db", required=True)
    worker_parser.add_argument("--rows", type=int, default=120_000)
    worker_parser.add_argument("--district", default="D01")

    args = parser.parse_args(argv)
    if args.command == "check":
        report = run_check(n_rows=args.rows, district=args.district, db_path=args.db)
        return 0 if report["checks_passed"] else 1
    if args.command == "setup":
        path = build_perf_database(args.db, n_rows=args.rows)
        print(json.dumps({"db": path, "rows": args.rows}, ensure_ascii=False))
        return 0
    if args.command == "worker":
        if args.mode == "full":
            result = _worker_full(args.db, args.rows)
        else:
            result = _worker_incremental(args.db, args.district, args.rows)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
