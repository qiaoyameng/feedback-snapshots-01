"""Command line entry point for the measurement handoff regression.

Examples
--------
``python -m measurement_handoff.cli demo --out measurement_handoff_output/demo``
    Run the fixed 24-incident curated set and render ``report.md``.

``python -m measurement_handoff.cli check``
    Run the full acceptance battery, including the 100k-row shard/order
    invariance and the 64 MiB memory budget.

``python -m measurement_handoff.cli memory-probe --total 100000``
    Run the 100k streaming pipeline in a fresh process and report peak
    tracemalloc/RSS memory as JSON.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__
from .acceptance import run_checks
from .audit import MemoryBudgetExceeded, compare_runs, run_audit
from .corpus import (
    DEFAULT_SEED,
    DEFAULT_TOTAL,
    curated_specs,
    generate_specs,
    write_corpus_dir,
)
from .report import write_report

if TYPE_CHECKING:
    from collections.abc import Sequence


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_demo(args: argparse.Namespace) -> int:
    out = Path(args.out)
    corpus_dir = out / "corpus"
    results_dir = out / "results"
    manifest = write_corpus_dir(curated_specs(), corpus_dir, volumes=args.volumes, seed=1)
    summary = run_audit(corpus_dir, results_dir, memory_budget_mib=args.memory_budget_mib)
    report_path = write_report(results_dir)
    print(
        f"demo corpus: {corpus_dir} ({manifest['total']} occurrences, "
        f"{len(manifest['volumes'])} volumes)"
    )
    print(f"ledger:      {results_dir / 'ledger.jsonl'}")
    print(f"collisions:  {results_dir / 'collisions.json'}")
    print(f"report:      {report_path}")
    print(f"digest:      {summary.ledger_digest}")
    return 0


def cmd_generate(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    corpus_dir = workdir / "corpus"
    specs = generate_specs(total=args.total, seed=args.seed)
    manifest = write_corpus_dir(
        specs,
        corpus_dir,
        volumes=args.volumes,
        shuffle_seed=args.shuffle_seed,
        seed=args.seed,
    )
    print(f"wrote {manifest['total']} occurrences in {len(manifest['volumes'])} volumes")
    print(f"corpus: {corpus_dir}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    corpus_dir = Path(args.corpus)
    out_dir = Path(args.out)
    volume_order: Sequence[str] | None = None
    if args.order_seed is not None:
        names = sorted(path.name for path in (corpus_dir / "volumes").glob("volume-*.bson"))
        rng = random.Random(args.order_seed)
        rng.shuffle(names)
        volume_order = names
    try:
        summary = run_audit(
            corpus_dir,
            out_dir,
            volume_order=volume_order,
            memory_budget_mib=args.memory_budget_mib,
        )
    except MemoryBudgetExceeded as exc:
        print(f"MEMORY BUDGET EXCEEDED: {exc}", file=sys.stderr)
        return 2
    report_path = write_report(out_dir) if args.report else None
    _print_json(summary.to_dict())
    if report_path is not None:
        print(f"report: {report_path}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    result = compare_runs(args.run_a, args.run_b)
    _print_json(result)
    return 0 if result["identical"] else 1


def cmd_check(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="mh-check-"))
    results = run_checks(workdir, include_scale=not args.curated_only)
    (workdir / "check-results.json").write_text(
        json.dumps([result.to_dict() for result in results], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    failed = 0
    for result in results:
        marker = "PASS" if result.ok else "FAIL"
        print(f"[{marker}] {result.name}")
        if not result.ok:
            failed += 1
            print(f"       {result.detail.splitlines()[0]}")
    print(f"\n{len(results) - failed}/{len(results)} checks passed; artifacts in {workdir}")
    return 0 if failed == 0 else 1


def cmd_memory_probe(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="mh-mem-"))
    corpus_dir = workdir / "corpus"
    out_dir = workdir / "results"
    specs = generate_specs(total=args.total, seed=args.seed)
    write_corpus_dir(specs, corpus_dir, volumes=args.volumes, seed=args.seed)
    try:
        summary = run_audit(corpus_dir, out_dir, memory_budget_mib=args.budget_mib)
    except MemoryBudgetExceeded as exc:
        _print_json({"ok": False, "error": str(exc), "workdir": str(workdir)})
        return 2
    payload = {
        "ok": True,
        "total": summary.total_rows,
        "ledger_digest": summary.ledger_digest,
        "tracemalloc_peak_mib": round(summary.tracemalloc_peak_mib, 3),
        "rss_max_mib": round(summary.rss_max_mib, 3),
        "budget_mib": args.budget_mib,
        "within_budget": summary.tracemalloc_peak_mib <= args.budget_mib,
        "workdir": str(workdir),
    }
    _print_json(payload)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="measurement_handoff",
        description="BSON <-> plain JSON / Canonical EJSON handoff regression",
    )
    parser.add_argument("--version", action="version", version=f"measurement_handoff {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="run the curated 24-incident set and write report.md")
    demo.add_argument("--out", default="measurement_handoff_output/demo")
    demo.add_argument("--volumes", type=int, default=2)
    demo.add_argument("--memory-budget-mib", type=int, default=64)
    demo.set_defaults(func=cmd_demo)

    generate = sub.add_parser("generate", help="generate a seeded BSON volume corpus")
    generate.add_argument("--workdir", default="measurement_handoff_output")
    generate.add_argument("--total", type=int, default=DEFAULT_TOTAL)
    generate.add_argument("--seed", type=int, default=DEFAULT_SEED)
    generate.add_argument("--volumes", type=int, default=8)
    generate.add_argument("--shuffle-seed", type=int, default=None)
    generate.set_defaults(func=cmd_generate)

    run = sub.add_parser("run", help="audit an existing corpus directory")
    run.add_argument("--corpus", required=True)
    run.add_argument("--out", required=True)
    run.add_argument(
        "--order-seed",
        type=int,
        default=None,
        help="shuffle volume processing order with this seed",
    )
    run.add_argument("--memory-budget-mib", type=int, default=64)
    run.add_argument("--no-report", dest="report", action="store_false")
    run.set_defaults(func=cmd_run, report=True)

    compare = sub.add_parser("compare", help="compare two audit result directories")
    compare.add_argument("run_a")
    compare.add_argument("run_b")
    compare.set_defaults(func=cmd_compare)

    check = sub.add_parser("check", help="run the full acceptance battery")
    check.add_argument("--workdir", default=None)
    check.add_argument("--curated-only", action="store_true")
    check.set_defaults(func=cmd_check)

    probe = sub.add_parser("memory-probe", help="run 100k pipeline and report memory")
    probe.add_argument("--total", type=int, default=DEFAULT_TOTAL)
    probe.add_argument("--seed", type=int, default=DEFAULT_SEED)
    probe.add_argument("--volumes", type=int, default=8)
    probe.add_argument("--budget-mib", type=int, default=64)
    probe.add_argument("--workdir", default=None)
    probe.set_defaults(func=cmd_memory_probe)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
