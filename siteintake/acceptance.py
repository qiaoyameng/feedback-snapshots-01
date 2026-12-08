"""Command-line acceptance entry point.

Run from the repository root with the project virtualenv::

    .venv/bin/python verify.py
    # or
    .venv/bin/python -m siteintake.acceptance --output acceptance-report.json

Exit code 0 means every acceptance clause (including the 100k p95 ratio
gate and journal reopen) passed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from siteintake.scenario import run_scenario

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORT = WORKSPACE_ROOT / "acceptance-report.json"
DEFAULT_STATE = WORKSPACE_ROOT / ".siteintake-state"


def run_acceptance(
    *,
    output: str | Path | None = None,
    state_dir: str | Path | None = None,
    perf_n: int = 100_000,
    run_perf: bool = True,
    keep_state: bool = True,
) -> dict[str, Any]:
    started = time.perf_counter()
    if state_dir is None:
        state_path = Path(tempfile.mkdtemp(prefix="siteintake-acceptance-"))
        keep_state = False
    else:
        state_path = Path(state_dir)
        state_path.mkdir(parents=True, exist_ok=True)

    report = run_scenario(state_path, perf_n=perf_n, run_perf=run_perf)
    report["duration_s"] = round(time.perf_counter() - started, 2)
    report["state_dir_kept"] = keep_state
    report["state_dir"] = str(state_path)

    output_path = Path(output) if output else DEFAULT_REPORT
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False),
        encoding="utf-8",
    )
    return report


def _print_summary(report: dict[str, Any]) -> None:
    print("=" * 78)
    print("GSB1109-PERSONAL-62933 site dual-channel CloudEvents acceptance")
    print("=" * 78)
    for check in report["checks"]:
        marker = "PASS" if check["status"] == "passed" else "FAIL"
        duration = ""
        detail = check.get("detail")
        if isinstance(detail, dict) and "_duration_ms" in detail:
            duration = f" ({detail['_duration_ms']} ms)"
        print(f"[{marker}] {check['id']}{duration}")
        if check["status"] != "passed":
            print(f"       error: {check.get('error')}")
            tb = check.get("traceback")
            if tb:
                for line in tb.splitlines()[-6:]:
                    print(f"       {line}")
    perf = None
    for check in report["checks"]:
        if check["id"].startswith("H_") and check["status"] == "passed":
            perf = check.get("detail") or {}
    if perf:
        mixed = perf.get("mixed_with_amqp_backlog", {})
        solo = perf.get("solo_http", {})
        print("-" * 78)
        print(
            f"Performance: n={perf.get('total_messages')} "
            f"solo HTTP p95={solo.get('http_p95_ms')} ms "
            f"mixed HTTP p95={mixed.get('http_p95_ms')} ms "
            f"ratio={perf.get('p95_ratio_mixed_over_solo')} "
            f"limit={perf.get('limit_ratio')} -> "
            f"{'PASS' if perf.get('passed') else 'FAIL'}"
        )
    print("-" * 78)
    print(
        f"Overall: {'ALL CHECKS PASSED' if report['all_passed'] else 'FAILURES PRESENT'}"
    )
    print(f"Report:  {DEFAULT_REPORT}")
    print(f"State:   {report.get('state_dir')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the site dual-channel acceptance")
    parser.add_argument(
        "--output", default=str(DEFAULT_REPORT), help="JSON report path"
    )
    parser.add_argument(
        "--state-dir", default=str(DEFAULT_STATE), help="receipt/journal state dir"
    )
    parser.add_argument(
        "--perf-n", type=int, default=100_000, help="mixed-load message count"
    )
    parser.add_argument(
        "--no-perf", action="store_true", help="skip the 100k performance gate"
    )
    parser.add_argument(
        "--temp-state", action="store_true", help="use a temporary state dir"
    )
    args = parser.parse_args(argv)

    state_dir = None if args.temp_state else args.state_dir
    report = run_acceptance(
        output=args.output,
        state_dir=state_dir,
        perf_n=args.perf_n,
        run_perf=not args.no_perf,
    )
    _print_summary(report)
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
