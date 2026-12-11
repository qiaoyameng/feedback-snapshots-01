"""Command line interface for the reconciliation toolkit.

Examples
--------
``python -m reconciliation demo --output reconciliation_output``
    Build every narrative version, the SQLite window library and the recovery
    self-check, then print the key totals.

``python -m reconciliation versions --root reconciliation_output``
    List every independently openable report version.

``python -m reconciliation open --root reconciliation_output --id R-MONTH-A-NEW-V2``
    Print one version as JSON.

``python -m reconciliation relationship --root reconciliation_output --id R-MONTH-A-NEW-V2``
    Show a version's totals against the paper edition it adopted.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .repository import VersionRepository
from .scenario import TASK_ID, build_canonical_scenario


def _print_json(payload: object) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _cmd_demo(args: argparse.Namespace) -> int:
    result = build_canonical_scenario(
        args.output,
        outside_count=args.outside_count,
        seed_library=not args.no_library,
        run_recovery_check=not args.skip_recovery_check,
    )
    summary = result.summary
    daily = summary["daily"]
    monthly = summary["monthly"]
    print(f"[{TASK_ID}] canonical reconciliation written to {Path(args.output).resolve()}")
    print("Daily")
    print(
        "  morning faithful      : paper={paper_total} actual={actual} pending={pending} "
        "status={status_zh}".format(**daily["morning_faithful"])
    )
    print(
        "  afternoon             : paper={paper_total} actual={actual} "
        "status={status_zh}".format(**daily["afternoon"])
    )
    third = daily["morning_with_third_confirmation"]
    print(
        "  morning third confirm : paper={paper_total} actual={actual} pending={pending} "
        "status={status_zh} dup_excluded={duplicate_old_four_not_counted}".format(**third)
    )
    conflict = daily["morning_official_edition_11"]
    print(
        "  morning official v11  : paper={paper_total} actual={actual} delta={conflict_delta} "
        "status={status_zh}".format(**conflict)
    )
    print("Monthly")
    print(
        "  slip A old            : paper={paper_total} received={received} pending={pending}".format(
            **monthly["slip_a_old"]
        )
    )
    print(
        "  slip A new (rev 4->6) : paper={paper_total} actual={actual_received} pending={pending}".format(
            **monthly["slip_a_new"]
        )
    )
    print(
        "  slip B own official   : paper={paper_total} actual={actual} pending={pending} "
        "uncovered={uncovered_keys}".format(**monthly["slip_b_official"])
    )
    overlap = monthly["intersection_day18"]
    print(
        "  intersection 18th      : coverage={coverage} confirmed={reconciliation_confirmed}".format(
            **overlap
        )
    )
    if result.library_stats.get("seeded"):
        window_delivery = json.loads(
            (Path(args.output) / "window_delivery.json").read_text(encoding="utf-8")
        )
        print(
            "Library                 : total={total_messages} outside_window={outside_window} "
            "in_window_delivered={delivered}".format(
                total_messages=result.library_stats["total_messages"],
                outside_window=result.library_stats["outside_window"],
                delivered=window_delivery["delivered_count"],
            )
        )
    if result.recovery_check:
        print(
            "Recovery self-check     : ok={ok}".format(ok=result.recovery_check.get("ok"))
        )
    return 0 if result.recovery_check.get("ok", True) else 1


def _cmd_versions(args: argparse.Namespace) -> int:
    repo = VersionRepository(args.root)
    _print_json([item.to_dict() for item in repo.list_versions()])
    return 0


def _cmd_open(args: argparse.Namespace) -> int:
    repo = VersionRepository(args.root)
    try:
        report = repo.open_version(args.id)
    except FileNotFoundError:
        print(f"version not found: {args.id}", file=sys.stderr)
        return 2
    _print_json(report.to_dict())
    return 0


def _cmd_relationship(args: argparse.Namespace) -> int:
    repo = VersionRepository(args.root)
    try:
        _print_json(repo.coverage_relationship(args.id))
    except FileNotFoundError:
        print(f"version not found: {args.id}", file=sys.stderr)
        return 2
    return 0


def _cmd_summary(args: argparse.Namespace) -> int:
    path = Path(args.root) / "summary.json"
    if not path.exists():
        print(f"summary not found: {path}", file=sys.stderr)
        return 2
    _print_json(json.loads(path.read_text(encoding="utf-8")))
    return 0


def build_parser(argv: Sequence[str] | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m reconciliation",
        description="Versioned paper-slip reconciliation toolkit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="Build the canonical GSB63113 scenario artifacts.")
    demo.add_argument("--output", default="reconciliation_output", help="artifact root directory")
    demo.add_argument("--outside-count", type=int, default=200_000, help="out-of-window library rows")
    demo.add_argument("--no-library", action="store_true", help="skip the SQLite 200k library")
    demo.add_argument("--skip-recovery-check", action="store_true", help="skip recovery self-check")
    demo.set_defaults(func=_cmd_demo)

    versions = sub.add_parser("versions", help="List committed report versions.")
    versions.add_argument("--root", default="reconciliation_output", help="repository root")
    versions.set_defaults(func=_cmd_versions)

    open_cmd = sub.add_parser("open", help="Open one report version as JSON.")
    open_cmd.add_argument("--root", default="reconciliation_output")
    open_cmd.add_argument("--id", required=True)
    open_cmd.set_defaults(func=_cmd_open)

    relationship = sub.add_parser("relationship", help="Show totals vs adopted paper edition.")
    relationship.add_argument("--root", default="reconciliation_output")
    relationship.add_argument("--id", required=True)
    relationship.set_defaults(func=_cmd_relationship)

    summary = sub.add_parser("summary", help="Print the canonical summary.json.")
    summary.add_argument("--root", default="reconciliation_output")
    summary.set_defaults(func=_cmd_summary)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser(argv)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
