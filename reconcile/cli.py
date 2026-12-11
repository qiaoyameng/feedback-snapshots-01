"""Command line entry points for the reconciliation ledgers.

Run ``python -m reconcile --help`` for the full list of subcommands.  Every
subcommand prints JSON so the results can be piped into other local tools.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from typing import Optional, Sequence

from reconcile.ledger import (
    AttachedDatabase,
    LedgerDatabase,
    ProvenanceMismatchError,
    ReconcileError,
    attach_database,
    build_ledger,
    explain_daily,
    export_issue_file,
    list_daily_objects,
    reopen_file,
    verify_issue,
)


def _print(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))


def _build(args: argparse.Namespace) -> int:
    ledger = build_ledger(args.db, args.name)
    try:
        _print(
            {
                "database_path": ledger.path,
                "database_name": ledger.database_name,
                "view_name": "daily",
                "source_sql": ledger.connection.execute(
                    "SELECT sql FROM sqlite_schema "
                    "WHERE type = 'view' AND name = 'daily'"
                ).fetchone()["sql"],
            }
        )
    finally:
        ledger.close()
    return 0


def _book(args: argparse.Namespace) -> int:
    with LedgerDatabase(args.db) as ledger:
        row = ledger.book(args.entry, args.at, args.status, args.amount)
    _print(row.as_dict())
    return 0


def _daily(args: argparse.Namespace) -> int:
    with LedgerDatabase(args.db) as ledger:
        if args.schema:
            if not args.schema.isidentifier():
                raise ValueError("schema must be a valid SQL identifier")
            rows = [
                dict(row)
                for row in ledger.connection.execute(
                    "SELECT rowid, entry_id, booked_at, status, amount "
                    "FROM " + args.schema + ".daily ORDER BY rowid"
                ).fetchall()
            ]
        else:
            rows = [row.as_dict() for row in ledger.daily_rows()]
        _print(
            {
                "database_name": ledger.database_name,
                "view": "daily" if not args.schema else args.schema + ".daily",
                "total": sum(int(row["amount"]) for row in rows),
                "rows": rows,
            }
        )
    return 0


def _publish(args: argparse.Namespace) -> int:
    with LedgerDatabase(args.db) as ledger:
        issue = ledger.publish_issue(
            args.issue, args.at, version=args.version
        )
        if args.export:
            export_issue_file(ledger, issue.issue_code, issue.version, args.export)
    payload = issue.as_dict()
    if args.export:
        payload["export_file"] = args.export
    _print(payload)
    return 0


def _export(args: argparse.Namespace) -> int:
    with LedgerDatabase(args.db) as ledger:
        path = export_issue_file(ledger, args.issue, args.version, args.out)
    _print({"export_file": str(path), "issue": args.issue, "version": args.version})
    return 0


def _reopen(args: argparse.Namespace) -> int:
    issue = reopen_file(args.file, database_path=args.db)
    _print(issue.as_dict())
    return 0


def _verify(args: argparse.Namespace) -> int:
    issue = reopen_file(args.file)
    try:
        result = verify_issue(issue, database_path=args.db)
    except ProvenanceMismatchError as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 2
    _print(result)
    return 0


def _explain(args: argparse.Namespace) -> int:
    with LedgerDatabase(args.db) as ledger:
        _print(ledger.explain_issue(args.issue, args.version))
    return 0


def _attach_info(info: AttachedDatabase) -> dict:
    return {
        "schema_name": info.schema_name,
        "file_path": info.file_path,
        "has_daily": info.has_daily,
        "daily_type": info.daily_type,
        "daily_sql": info.daily_sql,
    }


def _attach(args: argparse.Namespace) -> int:
    connection, attached = attach_database(args.main, args.peer, args.schema)
    try:
        explanation = explain_daily(connection)
        unqualified = connection.execute(
            "SELECT SUM(amount) AS total FROM daily"
        ).fetchone()["total"]
        qualified = connection.execute(
            "SELECT SUM(amount) AS total FROM " + args.schema + ".daily"
        ).fetchone()["total"]
        _print(
            {
                "attached": _attach_info(attached),
                "daily_objects": [
                    _attach_info(info) for info in list_daily_objects(connection)
                ],
                "effective": {
                    "schema_name": explanation["effective_schema"],
                    "file_path": explanation["effective_file"],
                    "daily_sql": explanation["effective_sql"],
                },
                "unqualified_daily_total": unqualified,
                "attached_daily_total": qualified,
            }
        )
    finally:
        connection.close()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m reconcile",
        description="Build SQLite reconciliation ledgers and verify report provenance.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="create a fresh ledger database")
    build.add_argument("--db", required=True)
    build.add_argument("--name", required=True, help="real database name")
    build.set_defaults(func=_build)

    book = subparsers.add_parser("book", help="insert one ledger entry")
    book.add_argument("--db", required=True)
    book.add_argument("--entry", required=True)
    book.add_argument("--at", required=True, dest="at")
    book.add_argument("--status", required=True, choices=["confirmed", "estimated"])
    book.add_argument("--amount", required=True, type=int)
    book.set_defaults(func=_book)

    daily = subparsers.add_parser("daily", help="query the daily view")
    daily.add_argument("--db", required=True)
    daily.add_argument(
        "--schema",
        default=None,
        help="query an attached schema's daily view instead of main.daily",
    )
    daily.set_defaults(func=_daily)

    publish = subparsers.add_parser("publish", help="freeze a new report issue")
    publish.add_argument("--db", required=True)
    publish.add_argument("--issue", required=True)
    publish.add_argument("--at", required=True)
    publish.add_argument("--version", type=int, default=None)
    publish.add_argument("--export", default=None)
    publish.set_defaults(func=_publish)

    export = subparsers.add_parser("export", help="export a published issue to JSON")
    export.add_argument("--db", required=True)
    export.add_argument("--issue", required=True)
    export.add_argument("--version", type=int, default=None)
    export.add_argument("--out", required=True)
    export.set_defaults(func=_export)

    reopen = subparsers.add_parser(
        "reopen", help="read an export file back without a database"
    )
    reopen.add_argument("--file", required=True)
    reopen.add_argument("--db", default=None, help="override the database path")
    reopen.set_defaults(func=_reopen)

    verify = subparsers.add_parser(
        "verify", help="verify an export against the real database"
    )
    verify.add_argument("--file", required=True)
    verify.add_argument("--db", default=None)
    verify.set_defaults(func=_verify)

    explain = subparsers.add_parser(
        "explain", help="show stored provenance of a published issue"
    )
    explain.add_argument("--db", required=True)
    explain.add_argument("--issue", required=True)
    explain.add_argument("--version", type=int, default=None)
    explain.set_defaults(func=_explain)

    attach = subparsers.add_parser(
        "attach", help="attach a peer database and resolve duplicate daily objects"
    )
    attach.add_argument("--main", required=True)
    attach.add_argument("--peer", required=True)
    attach.add_argument("--schema", default="peer")
    attach.set_defaults(func=_attach)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ReconcileError, sqlite3.Error, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
