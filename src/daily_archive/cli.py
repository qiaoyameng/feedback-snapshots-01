"""Small command line front end for the daily report archive."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .archive import Archive
from .models import (
    AmbiguousCodeError,
    ArchiveError,
    InvalidCursorError,
    PageRequest,
    SourceIdentity,
)

DEFAULT_DATABASE = "daily-reports.sqlite3"


def _item_dict(item: Any) -> dict[str, Any]:
    return item.to_dict()


def _emit(payload: Any) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="daily-archive")
    parser.add_argument(
        "--db",
        default=DEFAULT_DATABASE,
        help=f"SQLite archive path (default: {DEFAULT_DATABASE})",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest = subparsers.add_parser("ingest", help="archive one report JSON file")
    ingest.add_argument("report", type=Path, help="path to a report JSON file")
    ingest.add_argument(
        "--batch",
        action="store_true",
        help="treat the input as a JSON list of reports",
    )

    detail = subparsers.add_parser("show", help="show one item by original item id")
    detail.add_argument("item_id")
    detail.add_argument("--report-id", required=True)
    detail.add_argument(
        "--neighbors",
        type=int,
        default=0,
        metavar="N",
        help="also print N neighboring items on each side",
    )

    lookup = subparsers.add_parser(
        "find", help="find every item rendering a given display code"
    )
    lookup.add_argument("code")
    lookup.add_argument("--report-id", required=True)
    lookup.add_argument(
        "--unique",
        action="store_true",
        help="fail instead of listing several matches",
    )

    page = subparsers.add_parser("page", help="read a page and its neighborhoods")
    page.add_argument("--report-id", required=True)
    page.add_argument(
        "--after",
        help="continuation token or original item id to anchor the page",
    )
    page.add_argument("--limit", type=int, default=2)

    subparsers.add_parser("check", help="run SQLite integrity check")
    subparsers.add_parser("reports", help="list archived report ids")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        with Archive(args.db) as archive:
            if args.command == "ingest":
                data = json.loads(args.report.read_text(encoding="utf-8"))
                if args.batch:
                    if not isinstance(data, list):
                        raise ArchiveError("--batch expects a JSON list")
                    total = archive.archive_reports(data)
                    _emit({"archived_reports": len(data), "archived_items": total})
                else:
                    _emit({"archived_items": archive.archive_report(data)})
            elif args.command == "show":
                identity = SourceIdentity(args.report_id, args.item_id)
                item = archive.get_item(identity)
                if args.neighbors:
                    found = archive.neighbors(identity, limit=args.neighbors)
                    _emit(
                        {
                            "item": item.to_dict(),
                            "before": [_item_dict(x) for x in found["before"]],
                            "after": [_item_dict(x) for x in found["after"]],
                            "read_stats": found["read_stats"].to_dict(),
                        }
                    )
                else:
                    _emit(item.to_dict())
            elif args.command == "find":
                items = archive.find_by_display(
                    args.code,
                    report_id=args.report_id,
                    require_unique=args.unique,
                )
                _emit({"code": args.code, "items": [_item_dict(x) for x in items]})
            elif args.command == "page":
                request = PageRequest(
                    limit=args.limit,
                    after=_decode_cursor(args.after, args.report_id)
                    if args.after
                    else None,
                )
                _emit(archive.page(args.report_id, request).to_dict())
            elif args.command == "check":
                _emit({"integrity": archive.integrity_check()})
            elif args.command == "reports":
                _emit({"reports": archive.report_ids()})
    except (
        ArchiveError,
        InvalidCursorError,
        KeyError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        print(f"daily-archive: {exc}", file=sys.stderr)
        return 1
    except AmbiguousCodeError as exc:  # pragma: no cover - subclass ordering
        print(f"daily-archive: {exc}", file=sys.stderr)
        return 2
    return 0


def _decode_cursor(value: str, report_id: str) -> SourceIdentity:
    if ":" in value or value.startswith("{"):
        if value.startswith("{"):
            payload = json.loads(value)
            return SourceIdentity(payload["report_id"], payload["item_id"])
        return SourceIdentity(report_id, value)
    try:
        identity = SourceIdentity.decode(value)
    except InvalidCursorError:
        return SourceIdentity(report_id, value)
    return identity


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
