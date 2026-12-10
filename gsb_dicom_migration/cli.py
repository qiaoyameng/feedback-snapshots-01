"""Command line interface for the GSB-1109-63021 migration toolkit.

Examples
--------
python -m gsb_dicom_migration demo
python -m gsb_dicom_migration build --root artifacts/GSB1109-PERSONAL-63021
python -m gsb_dicom_migration run --root artifacts/GSB1109-PERSONAL-63021
python -m gsb_dicom_migration resume --root artifacts/GSB1109-PERSONAL-63021
python -m gsb_dicom_migration verify --root artifacts/GSB1109-PERSONAL-63021
python -m gsb_dicom_migration query --root artifacts/GSB1109-PERSONAL-63021 jia-doublewrite
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .archive import ArchiveCoordinator, MigrationInterrupted
from .catalog import build_vr_hints, load_config, load_old_profile
from .scenario import (
    DEFAULT_ROOT,
    build_expectations,
    build_export_uids,
    build_old_profile,
    build_world,
    run_demo,
)


def _coordinator(root: Path) -> ArchiveCoordinator:
    config = load_config(root / "config" / "device_sheet.json")
    profile_path = root / "config" / "old_station_profile.json"
    old_profile = load_old_profile(profile_path) if profile_path.exists() else build_old_profile()
    hints = build_vr_hints(config, old_profile)
    expectations = build_expectations()
    uids = build_export_uids(config)
    return ArchiveCoordinator(root, config, hints, expectations, uids)


def _cmd_demo(args: argparse.Namespace) -> int:
    result = run_demo(args.root, simulate_interruption=not args.no_interrupt)
    summary = result["summary"]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not summary["all_verifications_ok"]:
        print("VERIFICATION FAILURES PRESENT", file=sys.stderr)
        return 2
    print(f"\nReceipt issued: {summary['receipt_id']}")
    print(f"Artifacts root: {summary['root']}")
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    config = build_world(args.root, clean=args.clean)
    files = sorted((Path(args.root) / "corpus").glob("*.dcm"))
    print(f"Built scenario {config.batch_id}: {len(files)} DICOM originals under {args.root}")
    for path in files:
        print(f"  corpus/{path.name}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    root = Path(args.root)
    if not (root / "config" / "device_sheet.json").exists():
        build_world(root, clean=True)
    coordinator = _coordinator(root)
    try:
        receipt = coordinator.run(fault_after="new" if args.interrupt_after_new else None)
    except MigrationInterrupted as exc:
        print(f"Interrupted after {exc.phase}; state: {exc.state_path}")
        print("Run `resume` to complete the archive and issue the receipt.")
        return 3
    print(json.dumps({
        "receipt_id": receipt["receipt_id"],
        "status": receipt["status"],
        "new": receipt["export_sets"]["new_standard"]["count"],
        "legacy": receipt["export_sets"]["legacy_terminal"]["count"],
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    coordinator = _coordinator(Path(args.root))
    receipt = coordinator.resume()
    print(json.dumps({
        "receipt_id": receipt["receipt_id"],
        "status": receipt["status"],
        "new": receipt["export_sets"]["new_standard"]["count"],
        "legacy": receipt["export_sets"]["legacy_terminal"]["count"],
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    coordinator = _coordinator(Path(args.root))
    report = coordinator.verify_all_artifacts()
    failed = []
    for channel, items in report.items():
        for item in items:
            status = "OK " if item["ok"] else "FAIL"
            print(f"[{status}] {channel}:{item['record_id']} {item['path']}")
            if not item["ok"]:
                failed.append((channel, item["record_id"]))
                for check in item["checks"]:
                    if not check["passed"]:
                        print(f"    - {check['name']}: {check['detail']}")
    if failed:
        print(f"\n{len(failed)} product(s) failed verification", file=sys.stderr)
        return 2
    print("\nAll products verified.")
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    root = Path(args.root)
    index_path = root / "archive" / "query_index.json"
    if not index_path.exists():
        print(f"Query index not found: {index_path}; run `demo` or `run` first.", file=sys.stderr)
        return 1
    index = json.loads(index_path.read_text(encoding="utf-8"))
    if args.record_id:
        for entry in index["records"]:
            if entry["record_id"] == args.record_id:
                print(json.dumps(entry, ensure_ascii=False, indent=2))
                return 0
        print(f"Unknown record id: {args.record_id}", file=sys.stderr)
        return 1
    print(json.dumps(index, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gsb_dicom_migration",
        description="GSB1109-63021 DICOM private-option migration and archive toolkit",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=str(DEFAULT_ROOT),
                        help="artifact root (default: artifacts/GSB1109-PERSONAL-63021)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", parents=[common],
                            help="build world, simulate interruption, resume, verify")
    p_demo.add_argument("--no-interrupt", action="store_true", help="do not simulate interruption")
    p_demo.set_defaults(func=_cmd_demo)

    p_build = sub.add_parser("build", parents=[common], help="generate corpus and config only")
    p_build.add_argument("--clean", action="store_true", default=True)
    p_build.set_defaults(func=_cmd_build)

    p_run = sub.add_parser("run", parents=[common], help="run the archive pipeline")
    p_run.add_argument("--interrupt-after-new", action="store_true",
                       help="simulate interruption after the new export set")
    p_run.set_defaults(func=_cmd_run)

    p_resume = sub.add_parser("resume", parents=[common], help="resume an interrupted archive")
    p_resume.set_defaults(func=_cmd_resume)

    p_verify = sub.add_parser("verify", parents=[common], help="re-verify all products from bytes")
    p_verify.set_defaults(func=_cmd_verify)

    p_query = sub.add_parser("query", parents=[common], help="query the archive index for a record")
    p_query.add_argument("record_id", nargs="?", default=None)
    p_query.set_defaults(func=_cmd_query)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
