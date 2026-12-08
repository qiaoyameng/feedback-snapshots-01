#!/usr/bin/env python3
"""Run the 100k-entry / two-errata versioning performance and memory gates.

Usage:
    .venv/bin/python performance/vocab_benchmark.py [--repeats 7] [--load-repeats 3]

Exit code is non-zero if either the timing ratio gate (incremental new-batch
median < 1/3 of full reorganization median) or the 64 MiB added-peak gate fails.
The script also prints native-parity and throughput observations.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from material_vocab import run_random_parity
from material_vocab.benchmark import run_benchmark


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=7, help="timing median repeats")
    parser.add_argument("--load-repeats", type=int, default=3, help="cold batch-load repeats")
    parser.add_argument("--parity-trials", type=int, default=120, help="random parity trials")
    args = parser.parse_args()

    parity = run_random_parity(trials=args.parity_trials)
    print(f"=== native parity: {parity.trials} trials / {parity.rows_compared} rows, "
          f"failures={len(parity.failures)} ===")
    if parity.failures:
        print(parity.failures[:3])
        return 2

    result = run_benchmark(timing_repeats=args.repeats, load_repeats=args.load_repeats)
    result.print_report()

    ok = result.ratio_gate_passed and result.memory_gate_passed
    print(
        f"GATES: ratio {'PASS' if result.ratio_gate_passed else 'FAIL'} "
        f"({result.ratio_incremental_over_full:.5f} < {1 / 3:.4f}); "
        f"memory {'PASS' if result.memory_gate_passed else 'FAIL'} "
        f"({result.added_peak_mib:.2f} MiB < 64 MiB)"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
