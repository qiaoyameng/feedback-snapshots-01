from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .scenario import run_demo
from .service import DailyReportService, ReportDependencyNotReady, ReportNotFound


def emit_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def load_json_payload(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    if value.startswith("@"):
        path = Path(value[1:])
        return json.loads(path.read_text(encoding="utf-8"))
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("JSON payload must be an object")
    return parsed


def split_devices(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def add_db_argument(parser: argparse.ArgumentParser, *, default: Any = None) -> None:
    parser.add_argument(
        "--db",
        default=default,
        help="SQLite database path (default: daily_report.sqlite3)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m daily_report",
        description="Versioned merge of meter counts, quality conclusions and display dictionaries.",
    )
    add_db_argument(parser)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("init", help="Create or migrate the SQLite store")

    demo = subparsers.add_parser(
        "demo", help="Run the complete A/B correction and scope-wait scenario"
    )
    demo.add_argument("--out", help="Write the full JSON result to this file")
    demo.add_argument(
        "--no-reset", action="store_true", help="Do not delete an existing demo database"
    )

    record_meter = subparsers.add_parser("record-meter", help="Record one issued meter count")
    record_meter.add_argument("--json", required=True, help="JSON object or @file.json")

    record_quality = subparsers.add_parser("record-quality", help="Record one quality conclusion")
    record_quality.add_argument("--json", required=True, help="JSON object or @file.json")

    put_dictionary = subparsers.add_parser(
        "put-dictionary", help="Upsert one display dictionary entry"
    )
    put_dictionary.add_argument("--json", required=True, help="JSON object or @file.json")

    preflight = subparsers.add_parser(
        "preflight", help="Check whether a whole report edition is ready"
    )
    preflight.add_argument("--report-key", required=True)
    preflight.add_argument("--date", required=True)
    preflight.add_argument("--devices", required=True, help="Comma-separated group codes, e.g. A,B")
    preflight.add_argument("--shift", default="day")
    preflight.add_argument("--effective-at")
    preflight.add_argument("--locale", default="zh-CN")

    publish = subparsers.add_parser(
        "publish", help="Atomically publish one complete report edition"
    )
    publish.add_argument("--report-key", required=True)
    publish.add_argument("--date", required=True)
    publish.add_argument("--devices", required=True)
    publish.add_argument("--request-id")
    publish.add_argument("--shift", default="day")
    publish.add_argument("--effective-at")
    publish.add_argument("--duty-officer")
    publish.add_argument("--locale", default="zh-CN")

    report = subparsers.add_parser("report", help="Read a published report")
    report.add_argument("--report-key", required=True)
    report.add_argument("--version", type=int)

    reports = subparsers.add_parser("reports", help="List published versions")
    reports.add_argument("--report-key")

    meter = subparsers.add_parser("meter", help="Read one meter count and publication state")
    meter.add_argument("--count-id", required=True)

    quality = subparsers.add_parser("quality", help="Read one quality conclusion")
    quality.add_argument("--quality-id", required=True)

    dictionary = subparsers.add_parser("dictionary", help="Read one display dictionary entry")
    dictionary.add_argument("--key", required=True)
    dictionary.add_argument("--locale", default="zh-CN")
    dictionary.add_argument("--version", type=int)

    calculations = subparsers.add_parser(
        "calculations", help="Show persistent calculation reuse counters"
    )
    calculations.add_argument("--kind")

    for subparser in subparsers.choices.values():
        add_db_argument(subparser, default=argparse.SUPPRESS)

    return parser


def run_command(args: argparse.Namespace) -> int:
    db_path = args.db or "daily_report.sqlite3"

    if args.command == "demo":
        result = run_demo(db_path, reset=not args.no_reset)
        if args.out:
            Path(args.out).write_text(
                json.dumps(result, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
        emit_json(result)
        return 0 if result["ok"] else 1

    service = DailyReportService(db_path)
    try:
        if args.command == "init":
            emit_json({"ok": True, "db": db_path})
            return 0

        if args.command == "record-meter":
            payload = load_json_payload(args.json)
            result = service.record_meter_count(**payload)
            emit_json({"ok": True, "meter_count": result})
            return 0

        if args.command == "record-quality":
            payload = load_json_payload(args.json)
            result = service.record_quality_conclusion(**payload)
            emit_json({"ok": True, "quality_conclusion": result})
            return 0

        if args.command == "put-dictionary":
            payload = load_json_payload(args.json)
            dict_key = payload.pop("dict_key")
            label = payload.pop("label")
            result = service.upsert_dictionary_entry(dict_key, label, **payload)
            emit_json({"ok": True, "dictionary_entry": result})
            return 0

        if args.command == "preflight":
            plan = service.build_plan(
                report_key=args.report_key,
                report_date=args.date,
                device_codes=split_devices(args.devices),
                shift=args.shift,
                effective_at=args.effective_at,
                locale=args.locale,
            )
            emit_json(plan)
            return 0

        if args.command == "publish":
            result = service.publish_report(
                report_key=args.report_key,
                report_date=args.date,
                device_codes=split_devices(args.devices),
                request_id=args.request_id,
                shift=args.shift,
                effective_at=args.effective_at,
                duty_officer=args.duty_officer,
                locale=args.locale,
            )
            emit_json(result)
            return 0

        if args.command == "report":
            report = service.get_report(args.report_key, args.version)
            if report is None:
                emit_json(
                    {
                        "ok": False,
                        "error": "report_not_found",
                        "report_key": args.report_key,
                        "version": args.version,
                    }
                )
                return 1
            emit_json({"ok": True, "report": report})
            return 0

        if args.command == "reports":
            emit_json({"ok": True, "reports": service.list_reports(args.report_key)})
            return 0

        if args.command == "meter":
            meter_count = service.get_meter_count(args.count_id)
            if meter_count is None:
                emit_json(
                    {"ok": False, "error": "meter_count_not_found", "count_id": args.count_id}
                )
                return 1
            emit_json({"ok": True, "meter_count": meter_count})
            return 0

        if args.command == "quality":
            quality_conclusion = service.get_quality_conclusion(args.quality_id)
            if quality_conclusion is None:
                emit_json(
                    {
                        "ok": False,
                        "error": "quality_conclusion_not_found",
                        "quality_id": args.quality_id,
                    }
                )
                return 1
            emit_json({"ok": True, "quality_conclusion": quality_conclusion})
            return 0

        if args.command == "dictionary":
            dictionary_entry = service.get_dictionary_entry(
                args.key, locale=args.locale, version=args.version
            )
            if dictionary_entry is None:
                emit_json(
                    {"ok": False, "error": "dictionary_entry_not_found", "dict_key": args.key}
                )
                return 1
            emit_json({"ok": True, "dictionary_entry": dictionary_entry})
            return 0

        if args.command == "calculations":
            emit_json({"ok": True, "calculations": service.calculation_counts(args.kind)})
            return 0

        emit_json({"ok": False, "error": "unknown_command", "command": args.command})
        return 2
    except ReportDependencyNotReady as exc:
        emit_json({"ok": False, "status": "blocked", "plan": exc.plan})
        return 2
    except ReportNotFound as exc:
        emit_json({"ok": False, "error": "report_not_found", "message": str(exc)})
        return 1
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        emit_json({"ok": False, "error": "invalid_request", "message": str(exc)})
        return 1
    finally:
        service.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run_command(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
