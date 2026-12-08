"""Run the local consumer-recovery diagnostic.

Usage::

    python -m recovery_demo

The command is the "new process" part of the deliverable.  Generating the
interrupted state happens in a separate process (``python -m recovery_demo
prepare``), then this command reopens both databases, diagnoses the holes,
recovers them, replays a delayed acknowledgement, and compares the result
against an uninterrupted full replay.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .scenario import Paths, run_all


def _dump(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=str)


def populate_phase(workdir: Path) -> int:
    """Generate the topic and the interrupted state, then exit."""
    from .scenario import Paths, populate_topic, prepare

    paths = Paths(workdir)
    paths.reset()
    info = {"populate": populate_topic(paths), "prepare": prepare(paths)}
    print(_dump(info))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workdir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "_artifacts",
        help="Directory for the topic and consumer databases",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full machine-readable report instead of the summary",
    )
    parser.add_argument(
        "phase",
        nargs="?",
        choices=("all", "prepare", "recover"),
        default="all",
        help="all: one-process demo; prepare/recover: separate process steps",
    )
    args = parser.parse_args(argv)

    from .scenario import recover_only

    if args.phase == "prepare":
        return populate_phase(args.workdir)

    if args.phase == "recover":
        report = recover_only(Paths(args.workdir))
        print(_dump(report))
        return 0 if report["verify"]["identical"] else 1

    report = run_all(Paths(args.workdir))
    if args.json:
        print(_dump(report))
        return 0

    print("== Local consumer recovery diagnostic ==")
    print(f"populate: {report['populate']}")
    print(f"prepare:  {report['prepare']['read_messages']} reads, "
          f"{report['prepare']['seconds']}s")
    diagnose = report["diagnose"]["before"]
    print("\n-- Before recovery --")
    print("legacy max ledger  :", diagnose["legacy_max_ledger"])
    print("position ledger    :", diagnose["position_ledger"])
    print("planned reads      :", diagnose["planned_reads"])
    print("full replay reads  :", diagnose["full_replay_reads"])
    print("\n-- Pending records --")
    for plan in diagnose["partitions"]:
        pending = plan["pending"]
        if not pending:
            continue
        print(
            f"p{plan['partition']}: confirmed through {plan['confirmed_through']}, "
            f"highest receipt {plan['highest_receipt']}, "
            f"pending {len(pending)}, tail {plan['tail']}"
        )
        for item in pending[:4]:
            print(f"    offset {item['offset']}: {item['evidence']}")
        if len(pending) > 4:
            print(f"    ... {len(pending) - 4} more")
    print("\n-- Recovery --")
    recover = report["recover"]
    print("reads              :", recover["reads"])
    print("seconds            :", recover["seconds"])
    print("\n-- Delayed acknowledgement --")
    for label, result in report["stale_ack"].items():
        print(
            f"{label:16s} p{result['partition']}: {result['outcome']}, "
            f"position {result['position_before']} -> {result['position_after']}"
        )
    print("\n-- Verification vs full replay --")
    verify = report["verify"]
    print("identical          :", verify["identical"])
    print("mismatches         :", verify["mismatches"])
    print("baseline reads     :", verify["baseline_reads"])
    print("\n-- Confirmed ranges after recovery --")
    for row in verify["per_partition"]:
        print(
            f"p{row['partition']}: confirmed {row['confirmed_through']:>5} "
            f"(full replay {row['full_replay_through']:>5}, "
            f"match={row['match']})"
        )
    corr = report["correction"]["recovered"]["business"]
    print("\n-- Corrections --")
    for bizkey in ("acct-140", "acct-3877"):
        row = corr.get(bizkey)
        print(f"{bizkey}: revision={row['revision']} event={row['event_id']}")
    print("rejections:", report["correction"]["recovered"]["rejections"])
    print("\nreport digest:", report["_report_digest"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
