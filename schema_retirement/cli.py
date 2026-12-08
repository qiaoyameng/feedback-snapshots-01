"""Command line entry points.

``generate``   materialise the deterministic drill archive
``determine``  run a determination and write the JSON handover report
``explain``    print a consumer-oriented human summary of a report
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import scenario
from .determine import determine, write_determination


def _cmd_generate(args: argparse.Namespace) -> int:
    catalog = scenario.generate(args.root, as_of=args.as_of)
    print(
        json.dumps(
            {
                "root": str(Path(args.root).resolve()),
                "consumers": len(catalog["consumers"]),
                "volumes": len(catalog["volumes"]),
                "as_of": args.as_of,
            },
            sort_keys=True,
        )
    )
    return 0


def _cmd_determine(args: argparse.Namespace) -> int:
    report = determine(
        args.root,
        as_of=args.as_of,
        checkpoint=args.checkpoint,
        verify_cold=False if args.no_cold_read else True,
        refresh=args.refresh,
    )
    write_determination(report, args.out)
    print(json.dumps(report["summary"], indent=2, sort_keys=True))
    return 0


def _cmd_explain(args: argparse.Namespace) -> int:
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    for consumer in report["consumers"]:
        scope = ", ".join(
            f"{row['from']}..{row['until']}" for row in consumer["retirable_scope"]
        ) or "-"
        blocked = "; ".join(
            f"{row['volume']} ({row['kind']}: {row['reason']})"
            for row in consumer["blocked_segments"]
        ) or "-"
        issues = "; ".join(
            f"{row['receipt_id']}: {row['reason']}"
            for row in consumer["evidence_issues"]
        ) or "-"
        print(f"{consumer['consumer']} [{consumer['cohort']}] {consumer['verdict']}")
        print(f"  retirable: {scope}")
        print(f"  blocked:   {blocked}")
        print(f"  evidence:  {issues}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m schema_retirement")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="materialise the drill archive")
    gen.add_argument("--root", required=True)
    gen.add_argument("--as-of", default="2025-12-09")
    gen.set_defaults(func=_cmd_generate)

    det = sub.add_parser("determine", help="run one determination")
    det.add_argument("--root", required=True)
    det.add_argument("--out", required=True)
    det.add_argument("--as-of", default="2025-12-09")
    det.add_argument("--checkpoint", default=None)
    det.add_argument(
        "--refresh",
        action="store_true",
        help="ignore the checkpoint and cold-read every volume again",
    )
    det.add_argument("--no-cold-read", action="store_true")
    det.set_defaults(func=_cmd_determine)

    exp = sub.add_parser("explain", help="print a consumer summary")
    exp.add_argument("--report", required=True)
    exp.set_defaults(func=_cmd_explain)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
