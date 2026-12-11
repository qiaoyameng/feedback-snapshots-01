"""Command-line entry point for the versioned reporting demo and queries."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import service as svc

DEFAULT_DB = "demo.sqlite"
DEFAULT_OUT = "out"
PARK_BATCHES = ["P-001"]
Q_BATCHES = ["Q-001"]
UNATTRIBUTED_BATCHES = ["U-005"]
WINDOW_START = "2026-12-01T00:00:00Z"
WINDOW_END = "2026-12-31T23:59:59Z"


def _emit(payload: Any, path: Path | None, stdout: bool = True) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
    if stdout:
        print(text)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")


def _open(db: str) -> Any:
    path = Path(db)
    if not path.exists():
        raise SystemExit(f"database {db!r} does not exist; run `demo` first")
    return svc.connect(path)


def _report(conn: Any, scope_key: str, limit: int, after: str | None) -> dict[str, Any]:
    return svc.current_report(conn, scope_key, limit=limit, after=after)


def cmd_init(args: argparse.Namespace) -> int:
    conn = svc.setup_demo_database(args.db, unrelated=args.unrelated)
    conn.close()
    _emit(
        {
            "db": args.db,
            "unrelated_receipts": args.unrelated,
            "parks": ["P", "Q"],
        },
        None,
    )
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        if args.scope == svc.UNATTRIBUTED:
            version = svc.publish_unattributed_report(
                conn,
                batch_codes=args.batch or UNATTRIBUTED_BATCHES,
                received_from=args.received_from,
                received_to=args.received_to,
                note=args.note,
            )
        else:
            version = svc.publish_park_report(
                conn,
                args.scope,
                batch_codes=args.batch or (PARK_BATCHES if args.scope == "P" else Q_BATCHES),
                received_from=args.received_from,
                received_to=args.received_to,
                note=args.note,
            )
    finally:
        conn.close()
    _emit(version, Path(args.output) if args.output else None)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        if args.version is not None:
            payload = svc.query_version(conn, args.version, limit=args.limit, after=args.after)
        else:
            payload = _report(conn, args.scope, args.limit, args.after)
    finally:
        conn.close()
    _emit(payload, Path(args.output) if args.output else None)
    return 0


def cmd_deactivate(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        roster = svc.deactivate_warehouse(
            conn, args.park, args.warehouse, reason=args.reason, at=args.at
        )
    finally:
        conn.close()
    _emit(roster, Path(args.output) if args.output else None)
    return 0


def cmd_clarify(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        receipt = conn.execute(
            "SELECT id FROM receipt_line WHERE source_ref = ?", (args.receipt_ref,)
        ).fetchone()
        if receipt is None:
            raise SystemExit(f"receipt {args.receipt_ref!r} not found")
        result = svc.clarify_receipt(
            conn,
            int(receipt["id"]),
            args.park,
            args.warehouse,
            applied_by=args.applied_by,
            note=args.note,
        )
    except svc.AlreadyClarified as exc:
        _emit({"ok": False, "already_clarified": True, "error": str(exc)}, None)
        return 2
    finally:
        conn.close()
    _emit(result, Path(args.output) if args.output else None)
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        payload = {
            "versions": svc.list_versions(conn, scope_key=args.scope),
            "clarifications": svc.list_clarifications(conn),
        }
    finally:
        conn.close()
    _emit(payload, Path(args.output) if args.output else None)
    return 0


def cmd_emissions(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        payload = svc.list_emissions(conn, scope_key=args.scope)
    finally:
        conn.close()
    _emit(payload, Path(args.output) if args.output else None)
    return 0


def cmd_emit(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        emission = svc.record_emission(
            conn,
            args.version,
            issued_by=args.issued_by,
            purpose=args.purpose,
        )
    finally:
        conn.close()
    _emit(emission, Path(args.output) if args.output else None)
    return 0


def cmd_read_plan(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        payload = {
            "park": args.scope,
            "batch_codes": args.batch,
            "query_plan": svc.scoped_read_plan(
                conn,
                park_code=args.scope,
                batch_codes=args.batch,
                received_from=args.received_from,
                received_to=args.received_to,
            ),
            "indexed": svc.scoped_read_is_indexed(
                conn,
                park_code=args.scope,
                batch_codes=args.batch,
                received_from=args.received_from,
                received_to=args.received_to,
            ),
            "scoped_source_rows": svc.count_scoped_source_rows(
                conn,
                park_code=args.scope,
                batch_codes=args.batch,
                received_from=args.received_from,
                received_to=args.received_to,
            ),
        }
    finally:
        conn.close()
    _emit(payload, Path(args.output) if args.output else None)
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    try:
        payload = svc.recover_incomplete(conn)
        payload["current"] = {
            scope: _report(conn, scope, 50, None)["version_id"]
            for scope in ("P", "Q", svc.UNATTRIBUTED)
        }
    finally:
        conn.close()
    _emit(payload, Path(args.output) if args.output else None)
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    db = Path(args.db)
    out = Path(args.out)
    conn = svc.setup_demo_database(db, unrelated=args.unrelated)
    results: dict[str, Any] = {}
    try:
        meter = svc.ReadMeter()
        results["01_original_p"] = svc.publish_park_report(
            conn,
            "P",
            batch_codes=PARK_BATCHES,
            received_from=WINDOW_START,
            received_to=WINDOW_END,
            note="original roster",
            at="2026-12-10T08:00:00.000000Z",
            meter=meter,
        )
        results["02_original_q"] = svc.publish_park_report(
            conn,
            "Q",
            batch_codes=Q_BATCHES,
            note="Q delivery note",
            at="2026-12-10T08:01:00.000000Z",
        )
        results["03_unattributed"] = svc.publish_unattributed_report(
            conn,
            batch_codes=UNATTRIBUTED_BATCHES,
            note="receipt only says East Plant; park pending",
            at="2026-12-10T08:02:00.000000Z",
        )
        original_p = svc.query_version(conn, results["01_original_p"]["version_id"])
        original_q = svc.query_version(conn, results["02_original_q"]["version_id"])
        unattributed = svc.current_report(conn, svc.UNATTRIBUTED)
        results["04_original_totals"] = {
            "P": original_p["warehouse_totals"],
            "Q": original_q["warehouse_totals"],
            "unattributed": unattributed["total_quantity"],
            "a_line_count": sum(1 for line in original_p["lines"] if line["warehouse_code"] == "A"),
            "a_tag_codes": [
                line["tag_codes"] for line in original_p["lines"] if line["warehouse_code"] == "A"
            ],
        }
        results["05_p_first_page"] = svc.current_report(conn, "P", limit=1)
        old_p_version = results["05_p_first_page"]["version_id"]
        pending_receipt_id = int(
            conn.execute("SELECT id FROM receipt_line WHERE source_ref = 'RCV-U-005'").fetchone()[
                "id"
            ]
        )
        results["06_roster_p2"] = svc.deactivate_warehouse(
            conn,
            "P",
            "B",
            reason="B deactivated after the first P page was already read",
            at="2026-12-11T09:00:00.000000Z",
        )
        results["07_p_continued_old_cursor"] = svc.query_version(
            conn,
            old_p_version,
            limit=10,
            after=results["05_p_first_page"]["next_cursor"],
        )
        # Second connection: an independent reader opens the database and sees
        # the old published P version, unaffected by the roster change.
        reader = svc.connect(db, init=False)
        try:
            results["07b_second_connection_old_p"] = svc.current_report(reader, "P")
        finally:
            reader.close()
        results["08_current_p"] = svc.publish_park_report(
            conn,
            "P",
            batch_codes=PARK_BATCHES,
            received_from=WINDOW_START,
            received_to=WINDOW_END,
            note="B deactivated; B quantity falls to pending",
            at="2026-12-11T09:01:00.000000Z",
        )
        results["09_current_q_unchanged"] = svc.current_report(conn, "Q")
        # Second connection clarifies the pending receipt into Q/C while the
        # first connection keeps serving P. Both new results are independently
        # queryable afterwards.
        writer = svc.connect(db, init=False)
        try:
            results["10_clarify"] = svc.clarify_receipt(
                writer,
                pending_receipt_id,
                "Q",
                "C",
                applied_by="shift-lead",
                note="receipt confirmed as Q/C",
                at="2026-12-11T09:03:00.000000Z",
            )
        finally:
            writer.close()
        results["11_q_after_clarify"] = svc.current_report(conn, "Q")
        results["11b_p_after_clarify"] = svc.current_report(conn, "P")
        results["12_unattributed_after"] = svc.current_report(conn, svc.UNATTRIBUTED)
        results["13_history"] = {
            "versions": svc.list_versions(conn),
            "clarifications": svc.list_clarifications(conn),
        }

        try:
            svc.publish_park_report(
                conn,
                "P",
                batch_codes=PARK_BATCHES,
                received_from=WINDOW_START,
                received_to=WINDOW_END,
                note="subtotal written, member confirmation interrupted",
                at="2026-12-11T09:04:00.000000Z",
                fault_after_subtotal=True,
            )
        except svc.ReportAborted as exc:
            results["14_abort"] = {"aborted": True, "error": str(exc)}
        # Simulate the process dying: close and reopen the database, then read.
        conn.close()
        conn = svc.connect(db, init=False)
        results["15_read_after_abort"] = svc.current_report(conn, "P")
        results["16_recover"] = svc.recover_incomplete(conn)
        results["17_read_after_recover"] = svc.current_report(conn, "P")

        meter2 = svc.ReadMeter()
        results["18_scoped_rebuild"] = svc.publish_park_report(
            conn,
            "P",
            batch_codes=PARK_BATCHES,
            received_from=WINDOW_START,
            received_to=WINDOW_END,
            note="scoped rebuild with unrelated rows present",
            at="2026-12-11T09:05:00.000000Z",
            meter=meter2,
        )
        results["19_read_meter"] = meter2.to_dict()
        results["20_read_plan"] = {
            "query_plan": svc.scoped_read_plan(conn, park_code="P", batch_codes=PARK_BATCHES),
            "indexed": svc.scoped_read_is_indexed(conn, park_code="P", batch_codes=PARK_BATCHES),
            "scoped_source_rows": svc.count_scoped_source_rows(
                conn, park_code="P", batch_codes=PARK_BATCHES
            ),
            "total_receipt_rows": conn.execute("SELECT COUNT(*) AS n FROM receipt_line").fetchone()[
                "n"
            ],
        }
        results["21_emission_p_before"] = svc.record_emission(
            conn,
            results["01_original_p"]["version_id"],
            issued_by="night-shift",
            purpose="daily-report",
            at="2026-12-10T08:10:00.000000Z",
        )
        results["22_emission_p_after"] = svc.record_emission(
            conn,
            results["08_current_p"]["version_id"],
            issued_by="night-shift",
            purpose="daily-report",
            at="2026-12-11T09:10:00.000000Z",
        )
        results["23_emission_q_clarified"] = svc.record_emission(
            conn,
            results["10_clarify"]["applied_version"]["version_id"],
            issued_by="day-shift",
            purpose="daily-report",
            at="2026-12-11T10:00:00.000000Z",
        )
        results["24_emissions"] = svc.list_emissions(conn)
        q_versions_before = len(svc.list_versions(conn, scope_key="Q"))
        results["25_clarify_again"] = {
            "ok": False,
            "already_clarified": True,
            "version_count_before": q_versions_before,
        }
        try:
            svc.clarify_receipt(
                conn,
                pending_receipt_id,
                "Q",
                "C",
                applied_by="duplicate-attempt",
            )
        except svc.AlreadyClarified as exc:
            results["25_clarify_again"]["error"] = str(exc)
            results["25_clarify_again"]["version_count_after"] = len(
                svc.list_versions(conn, scope_key="Q")
            )
        results["26_verify"] = svc.verify_all(conn)
    finally:
        conn.close()

    for name, payload in results.items():
        _emit(payload, out / f"{name}.json", stdout=False)
    _emit(
        {
            "db": str(db),
            "out": str(out),
            "artifacts": len(results),
            "totals": {
                "original": {"A": 4, "B": 8, "C": 7, "unattributed": 5},
                "current_after_deactivation": {"A": 4, "pending": 8, "C": 7},
                "current_after_clarification": {"A": 4, "pending": 8, "C": 12},
            },
        },
        None,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="versioned-reporting")
    parser.add_argument("--db", default=DEFAULT_DB)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create and seed the database")
    p.add_argument("--unrelated", type=int, default=200_000)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("publish", help="publish a new immutable report version")
    p.add_argument("scope", choices=["P", "Q", "unattributed"])
    p.add_argument("--batch", action="append")
    p.add_argument("--received-from")
    p.add_argument("--received-to")
    p.add_argument("--note")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("report", help="query the current or a specific published version")
    p.add_argument("scope", nargs="?", default="P")
    p.add_argument("--version", type=int)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--after")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("deactivate", help="create a roster version with a warehouse disabled")
    p.add_argument("park")
    p.add_argument("warehouse")
    p.add_argument("--reason")
    p.add_argument("--at")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_deactivate)

    p = sub.add_parser("clarify", help="clarify a pending receipt exactly once")
    p.add_argument("receipt_ref")
    p.add_argument("park")
    p.add_argument("warehouse")
    p.add_argument("--applied-by", default="operator")
    p.add_argument("--note")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_clarify)

    p = sub.add_parser("history", help="list registered and published versions")
    p.add_argument("scope", nargs="?")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("emit", help="record that a version was sent to a consumer")
    p.add_argument("version", type=int)
    p.add_argument("--issued-by", default="operator")
    p.add_argument("--purpose", default="daily-report")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_emit)

    p = sub.add_parser("emissions", help="audit recorded emissions")
    p.add_argument("scope", nargs="?")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_emissions)

    p = sub.add_parser("read-plan", help="show the scoped read plan and row count")
    p.add_argument("scope", default="P")
    p.add_argument("--batch", action="append")
    p.add_argument("--received-from")
    p.add_argument("--received-to")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_read_plan)

    p = sub.add_parser("recover", help="remove unpublished drafts from an abort")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_recover)

    p = sub.add_parser("demo", help="run the complete scenario and write JSON artifacts")
    p.add_argument("--out", default=DEFAULT_OUT)
    p.add_argument("--unrelated", type=int, default=200_000)
    p.set_defaults(func=cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
