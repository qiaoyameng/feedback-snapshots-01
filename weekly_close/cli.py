"""Command-line entry point for the supplier weekly XLS reconciliation pipeline.

Examples
--------
Generate the canonical narrative workspace and run the full staged scenario
(including interruption recovery and duplicate upload):

    python -m weekly_close demo --workdir weekly_close_demo

Generate only the canonical ``.xls`` fixtures:

    python -m weekly_close fixtures --dir /path/to/inbox

Ingest an arbitrary inbox directory into a ledger and emit 出件 + audit:

    python -m weekly_close run --inbox ./inbox --state ./state --out ./out

Rebuild the item-by-item reconciliation from an existing ledger:

    python -m weekly_close reconcile --state ./state --out ./out

Show the current published ``(supplier, service_day)`` views:

    python -m weekly_close status --state ./state
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .engine import Pipeline
from .fixtures import build_canonical_workspace
from .reconcile import build_reconciliation, render_reconciliation_markdown
from .report import write_run_artifacts
from .scenario import run_scripted_demo, write_order_manifest
from .model import jsonable
from .store import atomic_write_json


def _cmd_demo(args: argparse.Namespace) -> int:
    evidence = run_scripted_demo(args.workdir)
    print(f"[weekly_close] canonical demo workspace: {evidence['workdir']}")
    print(f"[weekly_close] artifacts: {Path(evidence['artifacts']['outgoing_md'])}")
    print(f"[weekly_close] evidence: {Path(evidence['workdir']) / 'demo-evidence.json'}")
    print()
    for check in evidence["checks"]:
        mark = "PASS" if check["passed"] else "FAIL"
        print(f"  [{mark}] {check['id']}: {check['detail']}")
    print()
    summary = evidence["summary"]
    print(
        "[weekly_close] summary: "
        f"accepted={summary['batches_accepted']} rejected={summary['batches_rejected']} "
        f"duplicate={summary['batches_duplicate']} additions={summary['additions']} "
        f"corrections={summary['corrections']} cancellations={summary['cancellations']} "
        f"row_rejections={summary['row_rejections']}"
    )
    if not evidence["all_checks_passed"] or not evidence["reconciliation_all_checks_passed"]:
        print("[weekly_close] one or more verification checks failed", file=sys.stderr)
        return 1
    print("[weekly_close] all narrative checks passed")
    return 0


def _cmd_fixtures(args: argparse.Namespace) -> int:
    scenario = build_canonical_workspace(args.dir)
    manifest = write_order_manifest(scenario.inbox)
    print(f"[weekly_close] wrote canonical fixtures to {scenario.inbox}")
    for path in scenario.all_files():
        print(f"  - {path.name}")
    print(f"  - {manifest.name} (processing order)")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    with Pipeline(args.state) as pipeline:
        run_report = pipeline.run_inbox(args.inbox)
        reconciliation = build_reconciliation(pipeline)
        artifacts = write_run_artifacts(run_report, reconciliation, out_dir)
    print(f"[weekly_close] run {run_report.run_id} finished")
    print(json.dumps(run_report.summary(), ensure_ascii=False, indent=2))
    print(f"[weekly_close] outgoing document: {artifacts['outgoing_md']}")
    print(f"[weekly_close] reconciliation: {artifacts['reconciliation_md']}")
    if not reconciliation["all_checks_passed"]:
        print("[weekly_close] reconciliation checks reported failures", file=sys.stderr)
        return 2
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    with Pipeline(args.state) as pipeline:
        reconciliation = build_reconciliation(pipeline)
    json_path = out_dir / "reconciliation.json"
    md_path = out_dir / "reconciliation.md"
    atomic_write_json(json_path, reconciliation)
    md_path.write_text(render_reconciliation_markdown(reconciliation), encoding="utf-8")
    print(f"[weekly_close] wrote {json_path}")
    print(f"[weekly_close] wrote {md_path}")
    print(f"[weekly_close] all_checks_passed={reconciliation['all_checks_passed']}")
    return 0 if reconciliation["all_checks_passed"] else 2


def _cmd_status(args: argparse.Namespace) -> int:
    with Pipeline(args.state) as pipeline:
        views = pipeline._published_snapshot()
    payload = jsonable(views)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not views:
        print("[weekly_close] no published scopes yet")
        return 0
    for view in views:
        ids = ", ".join(record["record_id"] for record in view.get("records", []))
        print(
            f"{view['supplier']} / {view['service_day']}: "
            f"{view.get('edition_label')} (seq {view.get('seq')}, {view.get('kind')}) "
            f"-> {view.get('current_edition_uid')} | records: {ids}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m weekly_close",
        description="Supplier weekly XLS report reconciliation with coverage-proven edition swap.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="Build the canonical scenario and run the full verified narrative.")
    demo.add_argument("--workdir", default="weekly_close_demo", help="Workspace directory (default: weekly_close_demo)")
    demo.set_defaults(func=_cmd_demo)

    fixtures = sub.add_parser("fixtures", help="Write the canonical scenario .xls fixtures.")
    fixtures.add_argument("--dir", default="weekly_close_fixtures", help="Target workspace directory")
    fixtures.set_defaults(func=_cmd_fixtures)

    run = sub.add_parser("run", help="Ingest an inbox directory, build ledger and emit documents.")
    run.add_argument("--inbox", required=True, help="Directory containing supplier .xls files")
    run.add_argument("--state", required=True, help="Ledger state directory")
    run.add_argument("--out", required=True, help="Output directory for 出件 and reconciliation")
    run.set_defaults(func=_cmd_run)

    reconcile = sub.add_parser("reconcile", help="Rebuild the item-by-item reconciliation audit.")
    reconcile.add_argument("--state", required=True, help="Ledger state directory")
    reconcile.add_argument("--out", required=True, help="Output directory")
    reconcile.set_defaults(func=_cmd_reconcile)

    status = sub.add_parser("status", help="Show current published views.")
    status.add_argument("--state", required=True, help="Ledger state directory")
    status.add_argument("--json", action="store_true", help="Print full JSON views")
    status.set_defaults(func=_cmd_status)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
