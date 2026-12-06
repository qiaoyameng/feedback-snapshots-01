"""Command line interface for the daily reference-observation report.

Examples
--------
Run against the local HTTP sample (start it in another shell with
``python -m daily_report serve-sample``)::

    python -m daily_report run \
        --url http://127.0.0.1:18080 --project 42 \
        --workdir .daily_report_state --per-page 2

Start the scripted sample server::

    python -m daily_report serve-sample --scenario saga-transient --roster release

Regenerate a report from an existing store::

    python -m daily_report report --workdir .daily_report_state --round-id daily-...
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .collector import Collector
from .gitlab_source import GitLabSource
from .report import build_report, write_outputs
from .store import ReportStore


def _add_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", required=True, help="GitLab base URL, e.g. http://127.0.0.1:18080")
    parser.add_argument(
        "--project",
        required=True,
        help="GitLab project id or path-with-namespace, e.g. 42 or group/project",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GITLAB_TOKEN"),
        help="private token (defaults to $GITLAB_TOKEN; the local sample ignores it)",
    )
    parser.add_argument(
        "--workdir",
        default=".daily_report_state",
        help="directory holding report.db and generated reports (default: .daily_report_state)",
    )
    parser.add_argument("--round-id", default=None, help="resume/use an explicit round id")
    parser.add_argument("--per-page", type=int, default=20, help="commit page size")
    parser.add_argument("--max-pages", type=int, default=500, help="safety cap per ref chain")
    parser.add_argument("--max-attempts", type=int, default=3, help="bounded retries per request")
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=0.0,
        help="base backoff seconds between retries (doubles per attempt)",
    )
    parser.add_argument(
        "--no-reconcile",
        action="store_true",
        help="do not verify registry refs missing from the current roster",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="report output directory (default: <workdir>/reports/<round-id>)",
    )
    parser.add_argument(
        "--crash-after-page-save",
        type=int,
        default=None,
        metavar="PAGE",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--crash-exit-code",
        type=int,
        default=73,
        help=argparse.SUPPRESS,
    )


def _cmd_run(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    store = ReportStore(workdir / "report.db")
    source = GitLabSource(args.url, token=args.token, timeout=30.0)

    crash_callback = None
    if args.crash_after_page_save is not None:
        def _crash_callback() -> None:
            sys.stderr.write(
                f"\n[crash-injection] exiting with code {args.crash_exit_code} "
                "after page batch was saved but before progress checkpoint\n"
            )
            sys.stderr.flush()
            os._exit(args.crash_exit_code)  # noqa: PTH110 - intentional crash simulation

        crash_callback = _crash_callback

    collector = Collector(
        source,
        store,
        per_page=args.per_page,
        max_pages=args.max_pages,
        max_attempts=args.max_attempts,
        retry_base_delay=args.retry_delay,
        crash_after_page_save=args.crash_after_page_save,
        crash_callback=crash_callback,
    )
    try:
        summary = collector.run(
            project_ref=args.project,
            round_id=args.round_id,
            reconcile=not args.no_reconcile,
            report_dir=args.output,
        )
    finally:
        store.close()

    public = {k: v for k, v in summary.items() if k != "report"}
    print(json.dumps(public, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    store = ReportStore(Path(args.workdir) / "report.db")
    try:
        if args.round_id:
            round_id = args.round_id
        else:
            open_round = store.get_open_round()
            if open_round is None:
                rounds = store.conn.execute(
                    "SELECT round_id FROM rounds ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if rounds is None:
                    print("no rounds found in store", file=sys.stderr)
                    return 2
                round_id = rounds["round_id"]
        report = build_report(store, round_id)
        out_dir = Path(args.output) if args.output else Path(args.workdir) / "reports" / round_id
        paths = write_outputs(report, out_dir)
    finally:
        store.close()
    print(json.dumps({name: str(path) for name, path in paths.items()}, indent=2))
    return 0


def _cmd_serve_sample(args: argparse.Namespace) -> int:
    from .sample_server import main as sample_main

    return sample_main(
        ["--host", args.host, "--port", str(args.port),
         "--scenario", args.scenario, "--roster", args.roster]
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="daily_report",
        description="Daily GitLab project-commit and ref-observation report (python-gitlab).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run", help="collect one round and write the report")
    _add_run_args(run_parser)
    run_parser.set_defaults(func=_cmd_run)

    report_parser = sub.add_parser("report", help="(re)build report files from the store")
    report_parser.add_argument("--workdir", default=".daily_report_state")
    report_parser.add_argument("--round-id", default=None)
    report_parser.add_argument("--output", default=None)
    report_parser.set_defaults(func=_cmd_report)

    serve_parser = sub.add_parser("serve-sample", help="start the local HTTP GitLab sample")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=0)
    serve_parser.add_argument(
        "--scenario",
        choices=("baseline", "saga-transient", "saga-persistent", "saga-crash"),
        default="saga-transient",
    )
    serve_parser.add_argument("--roster", choices=("full", "release", "gap"), default="release")
    serve_parser.set_defaults(func=_cmd_serve_sample)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
