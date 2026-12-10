"""Command line interface for the batch collection/delivery capability."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .legacy import dump_xls_text
from .model import BatchFlowError, CrashSimulated
from .service import BatchFlow


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m xlrd.batchflow",
        description="Collect split old-Excel work pages into manifest batches and "
                    "deliver them to a receipt-bearing receiving station.",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--workdir", "-w", required=False,
                        help="Durable state/artifact directory (default: ./batchflow-work)")
    common.add_argument("--inbox", "-i",
                        help="Intake directory with the batch manifest and XLS pages")
    common.add_argument("--receiver", "-r",
                        help="Downstream receiving-station directory (default: <workdir>/receiver)")
    common.add_argument("--manifest", "-m",
                        help="Explicit manifest JSON/CSV path (default: auto-discover in inbox)")
    common.add_argument("--max-resident", type=int, default=3,
                        help="Maximum complete pages resident in memory (default: 3)")
    common.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="Create the working layout")

    collect = sub.add_parser("collect", parents=[common],
                             help="Recover, scan the inbox, assemble and deliver")
    collect.add_argument("--inject-fault", choices=("before-accept", "after-accept"),
                         help="Test hook: emulate a crash at one checkpoint point")

    run = sub.add_parser("run", parents=[common], help="Alias for collect")
    run.add_argument("--inject-fault", choices=("before-accept", "after-accept"),
                     help="Test hook: emulate a crash at one checkpoint point")

    ingest = sub.add_parser("ingest", parents=[common], help="Ingest specific XLS page files")
    ingest.add_argument("files", nargs="+", help="XLS page files")
    ingest.add_argument("--page-no", help="Explicit original work-page number for the file(s)")
    ingest.add_argument("--batch-id", help="Explicit stable batch id")
    ingest.add_argument("--force-legacy", action="store_true",
                        help="Route the file through the original single-page intake")

    sub.add_parser("recover", parents=[common],
                   help="Reconcile checkpoint against persistent receipts and resume")
    sub.add_parser("status", parents=[common], help="Show per-batch coverage and delivery state")
    coverage = sub.add_parser("coverage", parents=[common], help="Show page coverage")
    coverage.add_argument("--batch", "-b", help="Batch id (default: all)")
    sub.add_parser("audit", parents=[common], help="Cross-check logs, artifacts and receipts")
    verify_cmd = sub.add_parser("verify", parents=[common],
                                help="Alias for audit: verify logs, artifacts and receipts")
    verify_cmd.set_defaults(command="audit")

    receipt = sub.add_parser("receipt", help="Query a persistent batch receipt")
    receipt.add_argument("--receiver", "-r", required=True, help="Receiving-station directory")
    receipt.add_argument("--batch", "-b", required=True, help="Stable batch id")
    receipt.add_argument("--require", action="store_true", help="Exit 1 when no receipt exists")
    receipt.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    legacy = sub.add_parser("legacy", help="Run the original xlrd single-page XLS dump")
    legacy.add_argument("files", nargs="+", help="Normal old XLS work orders")

    sub.add_parser("manifest", parents=[common],
                   help="Print the resolved batch manifest")
    return parser


def _workdir(args: argparse.Namespace) -> Path:
    return Path(args.workdir) if args.workdir else Path("batchflow-work")


def _emit(payload: Any, as_json: bool, human: str | None = None) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    elif human is not None:
        print(human)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 0


def _fault_hook(point_name: str):
    target = "before_receiver_accept" if point_name == "before-accept" else "after_receiver_accept"
    fired = {"done": False}

    def hook(point: str, context: dict[str, Any]) -> None:
        if point == target and not fired["done"]:
            fired["done"] = True
            raise CrashSimulated(point, context)

    return hook


def _build_flow(args: argparse.Namespace, *, with_fault: bool = False) -> BatchFlow:
    fault_hook = None
    if with_fault and getattr(args, "inject_fault", None):
        fault_hook = _fault_hook(args.inject_fault)
    return BatchFlow(
        _workdir(args),
        inbox=args.inbox,
        receiver_dir=args.receiver,
        manifest=args.manifest,
        resident_limit=args.max_resident,
        fault_hook=fault_hook,
    )


SUBCOMMANDS = {
    "init", "collect", "run", "ingest", "recover", "status", "coverage",
    "audit", "verify", "receipt", "legacy", "manifest",
}
COLLECT_FLAGS = {"--inbox", "-i", "--workdir", "-w", "--receiver", "-r",
                 "--manifest", "-m", "--max-resident", "--json", "--inject-fault"}


def _normalize_argv(argv: Sequence[str] | None) -> list[str]:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] not in SUBCOMMANDS and raw[0] not in ("-h", "--help"):
        if any(token in COLLECT_FLAGS or token.startswith("--inbox=")
               or token.startswith("--workdir=") or token.startswith("--receiver=")
               or token.startswith("--manifest=") for token in raw):
            return ["collect", *raw]
    return raw


def _dispatch(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(_normalize_argv(argv))

    if args.command == "legacy":
        for filename in args.files:
            try:
                print(dump_xls_text(filename))
            except Exception as exc:  # noqa: BLE001 - CLI boundary
                print("ERROR reading %s: %s" % (filename, exc), file=sys.stderr)
                return 1
        return 0

    if args.command == "receipt":
        from .model import read_json, safe_name

        station = Path(args.receiver)
        receipt_path = station / "receipts" / ("%s.json" % safe_name(args.batch, "batch"))
        receipt = read_json(receipt_path)
        if receipt is None:
            _emit({"found": False, "batch_id": args.batch, "receiver": str(station)},
                  args.json, "No persistent receipt for batch %s" % args.batch)
            return 1 if args.require else 0
        _emit({"found": True, "receipt": receipt}, args.json,
              "Batch %s accepted as %s at %s" % (
                  args.batch, receipt.get("receipt_id"), receipt.get("accepted_at")))
        return 0

    if args.command == "init":
        flow = _build_flow(args)
        return _emit(
            {"workdir": str(flow.workdir), "receiver": str(flow.receiver_dir),
             "manifest_batches": flow.manifest.batch_ids()},
            args.json,
            "Initialized batchflow workdir at %s (receiver: %s, batches: %d)"
            % (flow.workdir, flow.receiver_dir, len(flow.manifest.specs)),
        )

    if args.command in ("collect", "run"):
        flow = _build_flow(args, with_fault=True)
        try:
            report = flow.collect()
        except CrashSimulated as crash:
            payload = {"crashed_at_checkpoint": crash.point, "context": crash.context,
                       "hint": "Run 'batchflow recover' (or collect again) to reconcile."}
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str), file=sys.stderr)
            return 75
        audit = report["audit"]
        summary = {
            "workdir": report["status"]["workdir"],
            "totals": report["status"]["totals"],
            "resources": report["status"]["resources"],
            "recovery_before": report["recovery_before"],
            "recovery_after": report["recovery_after"],
            "audit_ok": audit["ok"],
            "audit_problems": audit["problems"],
            "deliveries": [
                {"batch_id": entry["batch_id"],
                 "receipt_id": (entry.get("receipt") or {}).get("receipt_id"),
                 "attempts": entry.get("attempts")}
                for entry in report["status"]["delivery_list"]
            ],
        }
        human = "collect done: %s; audit=%s; peak resident=%s/%s" % (
            summary["totals"], "OK" if audit["ok"] else "PROBLEMS",
            summary["resources"].get("peak_resident"), summary["resources"].get("resident_limit"),
        )
        _emit(summary, args.json, human)
        return 0 if audit["ok"] else 2

    if args.command == "ingest":
        flow = _build_flow(args)
        results = []
        for filename in args.files:
            results.append(flow.ingest_file(
                filename, page_no=args.page_no, batch_id=args.batch_id,
                force_legacy=args.force_legacy,
            ).to_dict())
        flow._write_reports()
        return _emit({"ingested": results}, args.json,
                     "Ingested %d file(s); delivered batches: %s" % (
                         len(results),
                         sorted({bid for result in results for bid in result.get("delivered", [])}),
                     ))

    if args.command == "recover":
        flow = _build_flow(args)
        report = flow.recover()
        audit = flow.audit()
        payload = {"recovery": report.to_dict(), "audit_ok": audit["ok"],
                   "audit_problems": audit["problems"]}
        human = "recovery:\n  " + "\n  ".join(report.summary_lines())
        human += "\naudit: %s" % ("OK" if audit["ok"] else "; ".join(audit["problems"]))
        _emit(payload, args.json, human)
        return 0 if audit["ok"] else 2

    if args.command == "status":
        flow = _build_flow(args)
        status = flow.status()
        from .reports import render_status_text

        return _emit(status, args.json, render_status_text(status))

    if args.command == "coverage":
        flow = _build_flow(args)
        if args.batch:
            coverage_data = flow.coverage(args.batch)
            payload = {"coverage": coverage_data}
            coverages = [coverage_data]
        else:
            coverage_map = {bid: flow.coverage(bid) for bid in flow._known_batch_ids()}
            payload = {"coverage": coverage_map}
            coverages = list(coverage_map.values())
        if args.json:
            return _emit(payload, True)
        lines = []
        for coverage in coverages:
            missing = ", ".join(str(page["page_no"]) for page in coverage["missing_pages"]) or "-"
            lines.append("%s: %d/%d pages, complete=%s, missing=[%s]" % (
                coverage["batch_id"], coverage["received_count"], coverage["required_count"],
                coverage["complete"], missing))
        return _emit(payload, False, "\n".join(lines))

    if args.command == "audit":
        flow = _build_flow(args)
        report = flow.audit()
        lines = ["AUDIT %s" % ("OK" if report["ok"] else "FAILED")]
        for check in report["checks"]:
            lines.append("  [%s] %s %s" % ("PASS" if check["ok"] else "FAIL",
                                          check["name"], check["detail"]))
        _emit(report, args.json, "\n".join(lines))
        return 0 if report["ok"] else 2

    if args.command == "manifest":
        flow = _build_flow(args)
        return _emit(flow.manifest.to_dict(), args.json or True)

    parser.error("unknown command")
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _dispatch(argv)
    except CrashSimulated as crash:
        payload = {"crashed_at_checkpoint": crash.point, "context": crash.context}
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str), file=sys.stderr)
        return 75
    except (BatchFlowError, FileNotFoundError) as exc:
        print("batchflow: error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
