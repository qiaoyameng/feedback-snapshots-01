"""Command line interface for errata reconciliation.

Examples::

    errata-recon report \
        --workbook ledger_main.xls --page-id MAIN \
        --errata errata.txt --permits permits.json \
        --approvals approvals.json --origins origins.json \
        --permit-secret-file permit_secret.txt --out report.json

    errata-recon issue --journal journal.jsonl --ticket TICK-100 \
        --approval A-100

    errata-recon reopen --journal journal.jsonl --ticket TICK-100 --approval A-100

    errata-recon reissue --journal journal.jsonl --ticket TICK-100 --approval A-100

    errata-recon evidence --journal journal.jsonl --amount 120.00 \
        --workbook ledger_main.xls --errata errata.txt
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

from .engine import Reconciler
from .journal import Journal
from .model import Layout, ReconError, money
from .version import VersionError, apply_corrections, write_manifest
from .readers import (
    build_origin_index,
    read_approvals,
    read_errata,
    read_pages,
    read_permits,
)
from .render import render_evidence, render_report


def _load_secret(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def _load_pages(args: argparse.Namespace) -> List[Any]:
    page_map: Dict[str, str] = {}
    for item in args.page_map or []:
        if "=" not in item:
            raise ReconError("--page-map entry %r is not PAGE=FILE" % (item,))
        page_id, path = item.split("=", 1)
        page_map[page_id.strip()] = path.strip()
    paths = list(args.workbook or [])
    for path in page_map.values():
        if path not in paths:
            paths.append(path)
    if not paths:
        raise ReconError("at least one --workbook or --page-map entry is required")

    pages = []
    for path in paths:
        page_id = None
        mapped = [
            key
            for key, value in page_map.items()
            if os.path.abspath(value) == os.path.abspath(path)
        ]
        if mapped:
            page_id = mapped[0]
        elif len(paths) == 1 and args.page_id:
            page_id = args.page_id
        else:
            page_id = os.path.splitext(os.path.basename(path))[0]
        pages.extend(
            read_pages(
                path,
                sheet_names=args.sheet,
                layout=Layout.from_spec(args.layout),
                header_row=args.header_row,
                page_id=page_id,
            )
        )
    return pages


def _reconciler(args: argparse.Namespace) -> Reconciler:
    pages = _load_pages(args)
    errata = read_errata(args.errata)
    permits = read_permits(args.permits) if args.permits else []
    approvals = read_approvals(args.approvals) if args.approvals else []
    origins = (
        build_origin_index(pages, original_path=args.origins)
        if args.origins
        else []
    )
    journal = Journal(args.journal) if args.journal else None
    secret = _load_secret(args.permit_secret_file) or args.permit_secret
    return Reconciler(
        pages,
        errata,
        permits,
        approvals,
        origins,
        permit_secret=secret,
        journal=journal,
    )


def _write_json(path: Optional[str], payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)


def cmd_accept_entry(args: argparse.Namespace) -> int:
    journal = Journal(args.journal)
    entries = read_errata(args.errata)
    matching = [
        entry
        for entry in entries
        if entry.errata_id == args.errata_id
    ]
    if not matching:
        raise ReconError("unknown errata id %r" % (args.errata_id,))
    first = journal.accept_entry(matching[0])
    _write_json(
        args.out,
        {
            "status": "accepted" if first else "already_accepted",
            "errata_id": matching[0].errata_id,
            "approval_key": matching[0].approval_id or matching[0].ticket_id,
            "ticket_id": matching[0].ticket_id,
        },
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    reconciler = _reconciler(args)
    reconciler.resolve()
    payload = reconciler.report()
    if args.summary:
        payload = {
            "entries": payload["entries"],
            "pairs": payload["pairs"],
            "postings": payload["postings"],
        }
    if args.text:
        sys.stdout.write(render_report(payload))
    else:
        _write_json(args.out, payload)
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    reconciler = _reconciler(args)
    reconciler.resolve()
    if not args.errata_id:
        for errata_id, resolution in reconciler.resolutions.items():
            sys.stdout.write(
                "%s %s %s\n" % (errata_id, resolution.status, resolution.reason)
            )
        return 0
    resolution = reconciler.resolutions.get(args.errata_id)
    if resolution is None:
        sys.stderr.write("unknown errata id %r\n" % (args.errata_id,))
        return 2
    _write_json(args.out, resolution.to_dict())
    return 0


def cmd_issue(args: argparse.Namespace) -> int:
    journal = Journal(args.journal)
    result = journal.issue(args.ticket, args.approval, amount=args.amount)
    _write_json(args.out, result)
    return 0 if result["status"] in {"issued", "already_issued"} else 1


def cmd_accept(args: argparse.Namespace) -> int:
    journal = Journal(args.journal)
    from .model import Approval

    approval = Approval(
        approval_id=args.approval,
        approval_key=args.approval,
        ticket_id=args.ticket,
        side=args.side,
        amount=money(args.amount) if args.amount is not None else None,
        document=args.document or "",
        status="processed",
        processed_at=args.at or "",
    )
    first = journal.accept(approval)
    _write_json(
        args.out,
        {
            "status": "accepted" if first else "already_accepted",
            "approval_key": approval.approval_key,
            "ticket_id": approval.ticket_id,
            "side": approval.side,
            "document": approval.document,
        },
    )
    return 0


def cmd_reopen(args: argparse.Namespace) -> int:
    journal = Journal(args.journal)
    result = journal.reopen(args.ticket, args.approval)
    _write_json(args.out, result)
    return 0 if result["status"] == "reopened" else 1


def cmd_reopen_and_reissue(args: argparse.Namespace) -> int:
    journal = Journal(args.journal)
    result = journal.reopen_and_reissue(
        args.ticket, args.approval, amount=args.amount
    )
    _write_json(args.out, result)
    return 0 if result["status"] == "reissued_new_version" else 1


def cmd_supersede(args: argparse.Namespace) -> int:
    journal = Journal(args.journal)
    result = journal.supersede(args.ticket, args.approval)
    _write_json(args.out, result)
    return 0 if result["status"] == "superseded" else 1


def cmd_reissue(args: argparse.Namespace) -> int:
    journal = Journal(args.journal)
    result = journal.reissue(args.ticket, args.approval)
    _write_json(args.out, result)
    return 0 if result["status"] == "reissued" else 1


def cmd_apply(args: argparse.Namespace) -> int:
    reconciler = _reconciler(args)
    reconciler.resolve()
    try:
        manifest = apply_corrections(
            reconciler,
            args.source_workbook
            or (args.workbook[0] if args.workbook else (args.page_map or [""])[0].split("=", 1)[1]),
            args.output_workbook,
            version=args.version,
        )
    except VersionError as exc:
        sys.stderr.write("error: %s\n" % (exc,))
        return 3
    except (ReconError, VersionError) as exc:
        sys.stderr.write("error: %s\n" % (exc,))
        return 3
    if args.manifest:
        write_manifest(args.manifest, manifest)
    _write_json(args.out, manifest)
    return 0


def cmd_evidence(args: argparse.Namespace) -> int:
    if not args.amount and not args.document and not args.errata_id:
        raise ReconError("evidence needs --amount, --document or --errata-id")
    if args.errata_id and not args.amount:
        entries = read_errata(args.errata)
        matching = [entry for entry in entries if entry.errata_id == args.errata_id]
        if not matching:
            raise ReconError("unknown errata id %r" % (args.errata_id,))
        args.amount = matching[0].old
    journal = Journal(args.journal) if args.journal else None
    pages = _load_pages(args)
    errata = read_errata(args.errata) if args.errata else []
    permits = read_permits(args.permits) if args.permits else []
    origins = (
        build_origin_index(pages, original_path=args.origins) if args.origins else []
    )
    reconciler = Reconciler(
        pages,
        errata,
        permits,
        [],
        origins,
        permit_secret=_load_secret(args.permit_secret_file) or args.permit_secret,
        journal=journal,
    )
    reconciler.resolve()
    if args.document:
        payload = reconciler.evidence_for_document(args.document)
    else:
        payload = reconciler.evidence_for_amount(args.amount)
    if args.text:
        sys.stdout.write(render_evidence(payload))
    else:
        _write_json(args.out, payload)
    return 0


def _add_common(parser: argparse.ArgumentParser, workbook_required: bool = True) -> None:
    parser.add_argument(
        "--workbook",
        action="append",
        required=False,
        help="published .xls workbook (repeat for multiple files)",
    )
    parser.add_argument(
        "--page-map",
        action="append",
        help="map a page id to a workbook, e.g. MAIN=ledger_main.xls (repeatable)",
    )
    parser.add_argument("--page-id", help="page id for a single-workbook run")
    parser.add_argument(
        "--sheet",
        action="append",
        help="worksheet name (repeatable; default: every sheet)",
    )
    parser.add_argument(
        "--layout",
        help="column layout, e.g. txn=A,date=B,description=C,amount=D,side=E,document=F",
    )
    parser.add_argument("--header-row", type=int, default=1, help="1-based header row")
    parser.add_argument("--errata", help="TXT errata file")
    parser.add_argument("--permits", help="movement permit JSON/JSONL sidecar")
    parser.add_argument("--approvals", help="already-processed approval sidecar")
    parser.add_argument("--origins", help="original-document index JSON")
    parser.add_argument("--permit-secret", help="HMAC secret for signed permits")
    parser.add_argument("--permit-secret-file", help="file containing the HMAC secret")
    parser.add_argument("--journal", help="append-only issuance journal (JSONL)")
    parser.add_argument("--out", help="write JSON here instead of stdout")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="errata-recon",
        description="Reconcile published ledgers against TXT errata and approvals.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    report = subparsers.add_parser("report", help="resolve errata and write a report")
    _add_common(report)
    report.add_argument("--summary", action="store_true", help="omit page row inventory")
    report.add_argument("--text", action="store_true", help="print a text table instead of JSON")
    report.set_defaults(func=cmd_report)

    resolve = subparsers.add_parser("resolve", help="show one or all resolution decisions")
    _add_common(resolve)
    resolve.add_argument("--errata-id", help="show only this errata entry")
    resolve.set_defaults(func=cmd_resolve)

    issue = subparsers.add_parser("issue", help="issue an accepted approval")
    issue.add_argument("--journal", required=True)
    issue.add_argument("--ticket", required=True)
    issue.add_argument("--approval", required=True)
    issue.add_argument("--amount")
    issue.add_argument("--out")
    issue.set_defaults(func=cmd_issue)

    accept = subparsers.add_parser("accept", help="record one approval acceptance")
    accept.add_argument("--journal", required=True)
    accept.add_argument("--ticket", required=True)
    accept.add_argument("--approval", required=True)
    accept.add_argument("--side")
    accept.add_argument("--document")
    accept.add_argument("--amount")
    accept.add_argument("--at")
    accept.add_argument("--out")
    accept.set_defaults(func=cmd_accept)

    accept_entry = subparsers.add_parser(
        "accept-entry", help="accept one TXT errata entry against its approval"
    )
    accept_entry.add_argument("--journal", required=True)
    accept_entry.add_argument("--errata", required=True)
    accept_entry.add_argument("--errata-id", required=True)
    accept_entry.add_argument("--out")
    accept_entry.set_defaults(func=cmd_accept_entry)

    reopen = subparsers.add_parser("reopen", help="reopen a successfully issued ticket")
    reopen.add_argument("--journal", required=True)
    reopen.add_argument("--ticket", required=True)
    reopen.add_argument("--approval", required=True)
    reopen.add_argument("--out")
    reopen.set_defaults(func=cmd_reopen)

    reissue = subparsers.add_parser("reissue", help="re-send an already-issued approval")
    reissue.add_argument("--journal", required=True)
    reissue.add_argument("--ticket", required=True)
    reissue.add_argument("--approval", required=True)
    reissue.add_argument("--out")
    reissue.set_defaults(func=cmd_reissue)

    reopen_reissue = subparsers.add_parser(
        "reopen-reissue", help="reopen an issued ticket and issue its next version"
    )
    reopen_reissue.add_argument("--journal", required=True)
    reopen_reissue.add_argument("--ticket", required=True)
    reopen_reissue.add_argument("--approval", required=True)
    reopen_reissue.add_argument("--amount")
    reopen_reissue.add_argument("--out")
    reopen_reissue.set_defaults(func=cmd_reopen_and_reissue)

    supersede = subparsers.add_parser(
        "supersede", help="invalidate the current product of an issued ticket"
    )
    supersede.add_argument("--journal", required=True)
    supersede.add_argument("--ticket", required=True)
    supersede.add_argument("--approval", required=True)
    supersede.add_argument("--out")
    supersede.set_defaults(func=cmd_supersede)

    apply_parser = subparsers.add_parser(
        "apply", help="write a corrected workbook and application manifest"
    )
    _add_common(apply_parser, workbook_required=False)
    apply_parser.add_argument("--source-workbook", help="workbook to copy; defaults to --workbook")
    apply_parser.add_argument("--output-workbook", required=True)
    apply_parser.add_argument("--manifest", help="write the application manifest here")
    apply_parser.add_argument("--version", default="v-corrections")
    apply_parser.set_defaults(func=cmd_apply)

    evidence = subparsers.add_parser("evidence", help="find rows/permits/postings by amount")
    _add_common(evidence, workbook_required=False)
    evidence.add_argument("--amount", help="amount to trace")
    evidence.add_argument("--errata-id", help="trace the entry's amount")
    evidence.add_argument("--document", help="original document or transaction to trace")
    evidence.add_argument("--text", action="store_true", help="print a text view instead of JSON")
    evidence.set_defaults(func=cmd_evidence)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ReconError as exc:
        sys.stderr.write("error: %s\n" % (exc,))
        return 2
    except VersionError as exc:
        sys.stderr.write("error: %s\n" % (exc,))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
