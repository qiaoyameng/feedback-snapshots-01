from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import core


def _emit(value: object) -> None:
    sys.stdout.write(core.dumps(value))


def _add_db(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", default="var/device_merge.sqlite", help="SQLite database path")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="device-merge",
        description=(
            "Local device-number consolidation tool.  Every command reads a real "
            "SQLite database; read commands open it read-only."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create the database from schema.sql and seed.sql")
    _add_db(init)
    init.add_argument("--force", action="store_true", help="delete and rebuild an existing db")

    preflight = sub.add_parser(
        "preflight", help="read-only classification and planned moves for one or all groups"
    )
    _add_db(preflight)
    preflight.add_argument("--group", help="A, B, CP-NAME, ONE-SIDED (default: all)")
    preflight.add_argument(
        "--retain-acceptance-ref",
        help="separately approved business_ref to retain for an acceptance conflict",
    )
    preflight.add_argument("--out", help="also write the JSON result to this file")
    preflight.add_argument("--effective-at", default=core.DEFAULT_EFFECTIVE_AT)

    request = sub.add_parser(
        "request", help="record an approval and accept a merge submission (own transaction)"
    )
    _add_db(request)
    request.add_argument("--group", required=True)
    request.add_argument("--approval-ref", required=True)
    request.add_argument("--approved-by", required=True)
    request.add_argument("--request-id")
    request.add_argument("--retain-acceptance-ref")
    request.add_argument("--effective-at", default=core.DEFAULT_EFFECTIVE_AT)

    apply_cmd = sub.add_parser(
        "apply", help="atomically apply an accepted request; all-or-nothing"
    )
    _add_db(apply_cmd)
    apply_cmd.add_argument("--request-id", required=True)
    apply_cmd.add_argument(
        "--ready-file",
        help="write a marker after all writes are issued but before COMMIT",
    )
    apply_cmd.add_argument(
        "--continue-file",
        help="pause before COMMIT until this file exists; older readers keep the old state",
    )
    apply_cmd.add_argument("--pause-timeout", type=float, default=60.0)
    apply_cmd.add_argument(
        "--disconnect-before-commit",
        action="store_true",
        help="simulate an accepted request whose process dies before commit",
    )

    live = sub.add_parser("live", help="read current devices and references")
    _add_db(live)
    live.add_argument("--group")

    hist = sub.add_parser(
        "history", help="historical report by --as-of (original numbers and references)"
    )
    _add_db(hist)
    hist.add_argument("--as-of", required=True)
    hist.add_argument("--group")
    hist.add_argument("--out")

    ref = sub.add_parser("ref-history", help="all versions of one business reference")
    _add_db(ref)
    ref.add_argument("--business-ref", required=True)

    verify = sub.add_parser("verify", help="check initial/merged invariants and history")
    _add_db(verify)
    verify.add_argument("--out")

    demo = sub.add_parser(
        "demo", help="run the full transient-reader, rollback, retry and history scenario"
    )
    demo.add_argument("--workdir", default="var/demo")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            _emit(core.initialize(args.db, force=args.force))
        elif args.command == "preflight":
            result = core.preflight(
                args.db,
                group_code=args.group,
                retain_acceptance_ref=args.retain_acceptance_ref,
                effective_at=args.effective_at,
            )
            if args.out:
                core.write_json(args.out, result)
            _emit(result)
            # Preflight is a report: exit 0 means "the report was produced".
            # can_apply/status on each group carries the decision.
            return 0
        elif args.command == "request":
            _emit(
                core.request_merge(
                    args.db,
                    group_code=args.group,
                    approval_ref=args.approval_ref,
                    approved_by=args.approved_by,
                    request_id=args.request_id,
                    retain_acceptance_ref=args.retain_acceptance_ref,
                    effective_at=args.effective_at,
                )
            )
        elif args.command == "apply":
            _emit(
                core.apply_request(
                    args.db,
                    request_id=args.request_id,
                    ready_file=args.ready_file,
                    continue_file=args.continue_file,
                    disconnect_before_commit=args.disconnect_before_commit,
                    pause_timeout=args.pause_timeout,
                )
            )
        elif args.command == "live":
            _emit(core.live_read(args.db, group_code=args.group))
        elif args.command == "history":
            result = core.historical_report(
                args.db, as_of=args.as_of, group_code=args.group
            )
            if args.out:
                core.write_json(args.out, result)
            _emit(result)
        elif args.command == "ref-history":
            _emit(core.reference_history(args.db, business_ref=args.business_ref))
        elif args.command == "verify":
            result = core.verify(args.db)
            if args.out:
                core.write_json(args.out, result)
            _emit(result)
            return 0 if result["ok"] else 1
        elif args.command == "demo":
            from .demo import run_demo

            result = run_demo(Path(args.workdir))
            _emit(result)
            return 0 if result["ok"] else 1
    except core.ToolError as exc:
        _emit(exc.as_dict())
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _emit({"ok": False, "error": str(exc)})
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
