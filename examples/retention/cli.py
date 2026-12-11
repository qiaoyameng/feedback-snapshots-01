"""Local replay: report which originals can shorten their retention."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from kombu.retention import (
    evaluate,
    plan_json,
    recheck,
    recheck_json,
    release_evidence,
)
from kombu.retention.fixtures import DEFAULT_RUNTIME, build

DEFAULT_ROOT = Path("examples/retention/evidence")


def _row(result) -> str:
    output = "-" if result.output is None else result.output.status
    input_ = "-" if result.input is None else result.input.status
    return (
        f"{result.member_id:<28} {result.bundle_id:<18} "
        f"out={output:<18} in={input_:<18} state={result.state:<8} "
        f"independent={result.independent}"
    )


def _print_plan(plan) -> None:
    print(f"scenario: {plan.scenario_name} as_of={plan.as_of} "
          f"runtime={plan.runtime}")
    for decision in plan.decisions:
        print(
            f"\n[{decision.original.original_id}] {decision.decision.upper()} "
            f"({decision.original.size_bytes} bytes)")
        for line in decision.basis:
            print(f"  basis: {line}")
        for line in decision.blockers:
            print(f"  HOLD:  {line}")
        for item in decision.obligations:
            state = "satisfied" if item.satisfied else "unmet"
            window = "in-retention" if item.in_retention else "expired"
            print(
                f"  - {item.artifact}@{item.version} "
                f"[{item.consumer}] {window} {state}")
            for evidence in item.candidates:
                print(f"      {_row(evidence)}")
            for evidence in item.controls:
                print(f"      control {_row(evidence)}")
            if item.impact and not item.satisfied:
                print(f"      impact: {item.impact}")

    batch = plan.batch
    print("\nbatch:")
    print(f"  capacity_bytes: {batch.capacity_bytes}")
    print(f"  released: {batch.released}")
    print(f"  deferred_capacity: {batch.deferred_capacity}")
    print(f"  held: {batch.held}")
    print(f"  freed_bytes: {batch.freed_bytes}")
    print(f"  unused_bytes: {batch.unused_bytes}")
    for original_id, impacts in batch.impacts.items():
        print(f"  impact[{original_id}]: {impacts}")
    for original_id, versions in batch.dependencies.items():
        print(f"  depends[{original_id}]: {versions}")
    for original_id, versions in batch.missing_originals.items():
        print(f"  still-needed[{original_id}]: {versions}")


def _print_recheck(report) -> None:
    print(f"\nrecheck: {report.scenario_name} as_of={report.as_of} "
          f"runtime={report.runtime}")
    for item in report.versions:
        state = "reconstructable" if item.reconstructable else "NOT"
        window = "in-retention" if item.in_retention else "expired"
        print(
            f"\n{item.artifact}@{item.version} [{item.consumer}] "
            f"{window} -> {state}")
        print(
            f"  contract={item.contract_id} "
            f"output={item.required_output} input={item.required_input} "
            f"held_by={item.held_by}")
        for blocker in item.blockers:
            print(f"  BLOCK: {blocker}")
        for evidence in item.candidates:
            print(f"  {_row(evidence)}")
        for evidence in item.controls:
            print(f"  control {_row(evidence)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Replay short-term original retention decisions from real "
            "read-back results."))
    parser.add_argument(
        "--root", type=Path, default=DEFAULT_ROOT,
        help="directory used to materialize the replay fixture")
    parser.add_argument(
        "--reset", action="store_true",
        help="delete the fixture directory before rebuilding it")
    parser.add_argument(
        "--capacity", type=int, default=None,
        help="bytes available in the short-term cabinet batch")
    parser.add_argument(
        "--runtime", default=None,
        help="reader runtime used for every read (default: current)")
    parser.add_argument(
        "--json", action="store_true",
        help="emit machine-readable JSON instead of the audit report")
    parser.add_argument(
        "--recheck", action="store_true",
        help="only run the per-version office recheck")
    parser.add_argument(
        "--release", metavar="ORIGINAL_ID", default=None,
        help="print the release evidence for one original")
    parser.add_argument(
        "--quality-legacy-full", action="store_true",
        help="simulate the legacy quality copy being restored in full")
    parser.add_argument(
        "--finance-input-missing", action="store_true",
        help="simulate the finance history copy losing its original input")
    parser.add_argument(
        "--finance-history-missing", action="store_true",
        help=(
            "simulate only the current finance product being present while "
            "the earlier version is still in retention"))
    parser.add_argument(
        "--partial-quality", action="store_true",
        help="simulate a partially written current quality copy")
    parser.add_argument(
        "--quality-runtime", default=None,
        help="runtime used to open the legacy quality copy")
    parser.add_argument(
        "--finance-history-runtime", default=None,
        help="runtime used to open the finance history copies")
    parser.add_argument(
        "--finance-product", default="current",
        choices=("current", "old-only"),
        help=(
            "current keeps the current finance product; old-only makes the "
            "same-named copy render only the old layout"))
    args = parser.parse_args(argv)

    if args.reset and args.root.exists():
        shutil.rmtree(args.root)

    scenario = build(
        args.root,
        quality_legacy_full=args.quality_legacy_full,
        partial_quality=args.partial_quality,
        finance_product=args.finance_product,
        finance_input_missing=args.finance_input_missing,
        finance_history_missing=args.finance_history_missing,
        quality_runtime=(
            args.quality_runtime
            if args.quality_runtime is not None
            else "2025.06"
        ),
        finance_history_runtime=(
            args.finance_history_runtime
            if args.finance_history_runtime is not None
            else DEFAULT_RUNTIME
        ),
    )
    runtime = args.runtime

    if args.release:
        evidence = release_evidence(scenario, args.release, runtime=runtime)
        print(json.dumps(evidence, indent=2, ensure_ascii=False))
        return 0 if evidence["releasable"] else 2

    if args.recheck:
        report = recheck(scenario, runtime=runtime)
        if args.json:
            print(json.dumps(recheck_json(report), indent=2,
                             ensure_ascii=False))
        else:
            _print_recheck(report)
        return 0

    plan = evaluate(scenario, capacity_bytes=args.capacity, runtime=runtime)
    if args.json:
        print(json.dumps(plan_json(plan), indent=2, ensure_ascii=False))
    else:
        _print_plan(plan)
    return 0


if __name__ == '__main__':
    sys.exit(main())
