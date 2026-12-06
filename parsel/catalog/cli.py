from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path

from parsel.catalog.engine import Collector
from parsel.catalog.store import CatalogStore
from parsel.catalog.verify import (
    AcceptanceError,
    accept_manifest,
    accept_response,
    verify_provenance,
)


def _load_specs(dotted: str) -> dict:
    module_name, _, attr = dotted.partition(":")
    module = importlib.import_module(module_name)
    specs = getattr(module, attr or "SPECS")
    return dict(specs)


def _print(payload: object, exit_code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="parsel-catalog",
        description="Offline catalog collection, recovery and acceptance tool.",
    )
    parser.add_argument("--store", required=True, help="offline archive directory")
    parser.add_argument("--specs", help="dotted module:ATTR with CatalogSpec map")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("verify-archive", help="re-check hashes and references")

    run = sub.add_parser("run", help="fetch an index and collect one issue")
    run.add_argument("--catalog", required=True)
    run.add_argument("--issue", required=True)
    run.add_argument("--index-url", required=True)
    run.add_argument("--param", action="append", default=[])

    resume = sub.add_parser("resume", help="recover after an interruption")
    resume.add_argument("--catalog", required=True)
    resume.add_argument("--issue", required=True)

    gaps = sub.add_parser("gaps", help="report concrete blocking gaps")
    gaps.add_argument("--catalog", required=True)
    gaps.add_argument("--issue", required=True)

    publish = sub.add_parser("publish", help="publish a completed list")
    publish.add_argument("--catalog", required=True)
    publish.add_argument("--issue", required=True)

    accept = sub.add_parser(
        "accept-response", help="receive a response file for an open ticket"
    )
    accept.add_argument("--ticket", required=True)
    accept.add_argument("--body", required=True)
    accept.add_argument("--status", type=int, default=200)
    accept.add_argument("--content-type")

    provenance = sub.add_parser(
        "provenance", help="trace a record back to its stored page"
    )
    provenance.add_argument("--record", required=True)

    tickets = sub.add_parser("tickets", help="list open tickets")
    tickets.add_argument("--catalog")
    tickets.add_argument("--issue")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    with CatalogStore(args.store) as store:
        if args.command == "verify-archive":
            return _print(store.verify(), 0 if store.verify()["ok"] else 1)

        if args.command == "accept-response":
            body = Path(args.body).read_bytes()
            try:
                result = accept_response(
                    store,
                    args.ticket,
                    body,
                    status=args.status,
                    content_type=args.content_type,
                )
            except AcceptanceError as exc:
                return _print({"ok": False, "error": str(exc)}, 2)
            return _print(result)

        if args.command == "provenance":
            try:
                result = verify_provenance(store, args.record)
            except AcceptanceError as exc:
                return _print({"ok": False, "error": str(exc)}, 2)
            return _print(result, 0 if result["ok"] else 1)

        if args.command == "tickets":
            rows = store.open_tickets(args.catalog, args.issue)
            return _print(
                {
                    "open_tickets": [
                        {
                            "ticket_id": row["ticket_id"],
                            "catalog": row["catalog"],
                            "issue": row["issue"],
                            "branch_id": row["branch_id"],
                            "attempt": row["attempt"],
                            "kind": row["kind"],
                            "request_key": row["request_key"],
                        }
                        for row in rows
                    ]
                }
            )

        if args.command == "publish":
            result = accept_manifest(store, args.catalog, args.issue)
            return _print(result, 0 if result["ok"] else 1)

        if args.command == "gaps":
            return _print(
                {"gaps": [gap.__dict__ for gap in store.gaps(args.catalog, args.issue)]}
            )

        if not args.specs:
            parser.error("--specs is required for this command")
        specs = _load_specs(args.specs)
        collector = Collector(store, specs)

        if args.command == "run":
            params = dict(item.split("=", 1) for item in args.param)
            index = collector.fetch_index(
                args.catalog, args.issue, args.index_url, params
            )
            statuses = collector.collect(args.catalog, args.issue)
            return _print(
                {
                    "catalog": args.catalog,
                    "issue": args.issue,
                    "branches": [b.branch_id for b in index.branches],
                    "statuses": {k: v.value for k, v in statuses.items()},
                    "gaps": [
                        gap.__dict__ for gap in store.gaps(args.catalog, args.issue)
                    ],
                    "complete": store.is_complete(args.catalog, args.issue),
                }
            )

        if args.command == "resume":
            return _print(collector.resume(args.catalog, args.issue))

    return 0


if __name__ == "__main__":
    sys.exit(main())
