"""Command line interface for the claims migration ledger."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .allocate import allocate_cents
from .money import format_yuan
from .scenario import run_demo


def _command_demo(args: argparse.Namespace) -> int:
    result = run_demo(out_dir=args.out, fixtures_dir=args.fixtures)
    print(f"reports written to {result.out_dir}")
    for name, path in result.output_paths.items():
        print(f"  - {name}: {path}")
    print("\nkey checks:")
    for check, passed in result.checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check}")
    failed = [name for name, passed in result.checks.items() if not passed]
    if failed:
        print(f"\n{len(failed)} scenario check(s) failed: {failed}", file=sys.stderr)
        return 1
    headline = result.summary["headline_10_yuan_three_equal_details"]
    print(
        "\nheadline allocation: "
        f"{headline['total_yuan']} yuan -> {', '.join(headline['allocated_yuan'])} "
        f"(tail cent -> line {headline['tail_cent_line_no']})"
    )
    return 0


def _command_split(args: argparse.Namespace) -> int:
    total_cents = int(round(float(args.amount) * 100))
    allocation = allocate_cents(total_cents, args.weights)
    print(json.dumps(allocation.as_dict(), ensure_ascii=False, indent=2))
    print("sum:", format_yuan(allocation.sum_cents))
    return 0


def _command_fixtures(_args: argparse.Namespace) -> int:
    script = Path(__file__).resolve().parent.parent / "scripts" / "build_claim_fixtures.py"
    import runpy

    runpy.run_path(str(script), run_name="__main__")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m claims_ledger",
        description="Legacy XLS claims migration allocation and ledger workflow.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_parser = subparsers.add_parser("demo", help="run the full GSB1109-63014 scenario")
    demo_parser.add_argument("--out", default=None, help="output directory (default: claims_output/)")
    demo_parser.add_argument("--fixtures", default=None, help="fixture directory override")
    demo_parser.set_defaults(func=_command_demo)

    split_parser = subparsers.add_parser("split", help="allocate an amount by weights in exact cents")
    split_parser.add_argument("amount", help="total amount in yuan, e.g. 10.00")
    split_parser.add_argument("weights", nargs="+", type=float, help="detail weights, e.g. 1 1 1")
    split_parser.set_defaults(func=_command_split)

    fixtures_parser = subparsers.add_parser("build-fixtures", help="(re)generate canonical XLS fixtures")
    fixtures_parser.set_defaults(func=_command_fixtures)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
