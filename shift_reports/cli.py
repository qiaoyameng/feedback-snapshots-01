"""JSON and command-line entry points for reproducible shift reports."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Optional, Sequence

from .compare import build_daily_report
from .model import (
    Capture,
    ReportError,
    ReportPolicy,
    ShiftSchedule,
    parse_captures,
)
from .release import (
    export_release,
    list_releases,
    open_release,
    save_release,
    verify_release,
)


def _load_json(path: str | Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _parse_datetime(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _schedule_from(data: Mapping[str, Any]) -> ShiftSchedule:
    if "schedule" in data:
        return ShiftSchedule.from_dict(data["schedule"])
    return ShiftSchedule.from_dict(data)


def _captures_from(data: Any) -> Sequence[Capture]:
    if isinstance(data, list):
        return parse_captures(data)
    if isinstance(data, dict) and "captures" in data:
        return parse_captures(data["captures"])
    raise ReportError("capture input must be a list or an object with 'captures'")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="shift-reports",
        description="Build and verify shift-stratified packaging reports.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build")
    build.add_argument("--captures", required=True, help="capture JSON file")
    build.add_argument("--schedule", required=True, help="schedule JSON file")
    build.add_argument("--policy", help="policy JSON file")
    build.add_argument("--release-id", required=True)
    build.add_argument("--output", help="write report JSON here")
    build.add_argument("--generated-at", help="ISO-8601 generation time")

    daily = subparsers.add_parser("daily")
    daily.add_argument("--captures", required=True, help="capture JSON file")
    daily.add_argument("--schedule", required=True, help="schedule JSON file")
    daily.add_argument("--policy", help="policy JSON file")
    daily.add_argument("--release-id", default="preview")
    daily.add_argument("--output", help="write report JSON here")

    save = subparsers.add_parser("save")
    save.add_argument("--captures", required=True, help="capture JSON file")
    save.add_argument("--schedule", required=True, help="schedule JSON file")
    save.add_argument("--policy", help="policy JSON file")
    save.add_argument("--release-id", required=True)
    save.add_argument("--releases-dir", required=True)
    save.add_argument("--note", default="")
    save.add_argument("--generated-at", help="ISO-8601 generation time")

    open_cmd = subparsers.add_parser("open")
    open_cmd.add_argument("--releases-dir", required=True)
    open_cmd.add_argument("release_id")

    verify = subparsers.add_parser("verify")
    verify.add_argument("--releases-dir", required=True)
    verify.add_argument("release_id")

    listing = subparsers.add_parser("list")
    listing.add_argument("--releases-dir", required=True)

    export = subparsers.add_parser("export")
    export.add_argument("--releases-dir", required=True)
    export.add_argument("--output-dir", required=True)
    export.add_argument("release_id")

    args = parser.parse_args(argv)

    try:
        if args.command in ("build", "daily"):
            capture_data = _load_json(args.captures)
            captures = _captures_from(capture_data)
            schedule = _schedule_from(_load_json(args.schedule))
            policy = (
                ReportPolicy.from_dict(_load_json(args.policy))
                if args.policy else ReportPolicy()
            )
            report = build_daily_report(
                release_id=args.release_id,
                captures=captures,
                schedule=schedule,
                policy=policy,
                generated_at=_parse_datetime(
                    getattr(args, "generated_at", None)
                ),
            )
            text = _dump_json(report)
            if args.output:
                Path(args.output).write_text(text, encoding="utf-8")
            else:
                print(text)
            return 0
        if args.command == "save":
            captures = _captures_from(_load_json(args.captures))
            schedule = _schedule_from(_load_json(args.schedule))
            policy = (
                ReportPolicy.from_dict(_load_json(args.policy))
                if args.policy else ReportPolicy()
            )
            manifest = save_release(
                releases_dir=args.releases_dir,
                release_id=args.release_id,
                captures=captures,
                schedule=schedule,
                policy=policy,
                generated_at=_parse_datetime(args.generated_at),
                note=args.note,
            )
            print(_dump_json(manifest))
            return 0
        if args.command == "open":
            print(_dump_json(open_release(args.releases_dir, args.release_id)))
            return 0
        if args.command == "verify":
            result = verify_release(args.releases_dir, args.release_id)
            print(_dump_json(result))
            return 0 if result["ok"] else 1
        if args.command == "list":
            print(_dump_json(list_releases(args.releases_dir)))
            return 0
        if args.command == "export":
            print(_dump_json(export_release(
                args.releases_dir, args.release_id, args.output_dir
            )))
            return 0
    except (ReportError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
