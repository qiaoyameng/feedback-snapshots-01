#!/usr/bin/env python3
"""Run the GSB1109-PERSONAL-62849 scenario across real process restarts.

Timeline:

1. Phase 1 worker imports v1 blocks A and B. A succeeds; B's business rows and
   receipt commit atomically, then the worker is killed with ``os._exit(86)``
   before returning B's success acknowledgement - the "committed but the outer
   layer exited before receiving success" incident. Block C (unconvertible
   price "面议") is still inside the preserved v1 original file.
2. While the worker is dead, the supplier replaces the file at the SAME path
   with v2 (A identical digest, B changed, C fixed).
3. Phase 2 worker starts a fresh importer on the same SQLite database and
   archive: it reconciles v1 A/B from durable receipts, re-drives v1 C from the
   archived original (recording the pending value), registers v2 as a new
   version, reuses v2/A from v1/A, rejects the stale old-B retransmit against
   the v2 manifest, reprocesses the new B and fixed C, and switches the
   published pointer to v2 only at quorum.

Usage:

    .venv/bin/python examples/run_supplier_scenario.py [--workdir DIR]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from supplier_batch import scenario_data  # noqa: E402
from supplier_batch.demo_worker import CRASH_EXIT_CODE  # noqa: E402


def run_worker(phase: str, workdir: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "supplier_batch.demo_worker",
            phase,
            "--workdir",
            str(workdir),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        check=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workdir",
        default=tempfile.mkdtemp(prefix="supplier-batch-real-crash-"),
        help="Directory for the database, archive and incoming files",
    )
    args = parser.parse_args()
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    incoming = workdir / "incoming" / scenario_data.PATH_BASENAME

    print(f"[driver] workdir: {workdir}")
    print("[driver] phase 1: import v1 A/B, then hard-crash after B commit")
    phase1 = run_worker("phase1", workdir)
    print(
        f"[driver] phase1 exit code: {phase1.returncode} (expected {CRASH_EXIT_CODE})"
    )
    if phase1.returncode != CRASH_EXIT_CODE:
        print("[driver] EXAMPLE_RESULT=FAIL (phase 1 did not crash as simulated)")
        return 1

    print(f"[driver] supplier replaces the same path with v2: {incoming}")
    scenario_data.write_v2_bundle(incoming)

    print("[driver] phase 2: fresh process recovery + v2 choreography")
    phase2 = run_worker("phase2", workdir)
    if phase2.returncode != 0:
        print("[driver] EXAMPLE_RESULT=FAIL (phase 2 checks failed)")
        return 1

    print("[driver] EXAMPLE_RESULT=PASS")
    print(
        f"[driver] inspect the database with: sqlite3 {workdir / 'state' / 'supplier.db'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
