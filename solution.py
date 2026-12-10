#!/usr/bin/env python3
"""Canonical entry point for the GSB-1109-PERSONAL-63021 migration task.

Running this script builds the fictional pixel-free DICOM corpus and device
sheet, simulates an archive interruption after the new-standard export set,
resumes the archive, verifies every product from its actual bytes and writes
the single success receipt under ``artifacts/GSB1109-PERSONAL-63021/``.

The reusable library lives in :mod:`gsb_dicom_migration`; the full
clause-by-clause mapping is in ``GSB1109-63021_SOLUTION.md``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from gsb_dicom_migration.scenario import DEFAULT_ROOT, run_demo


def main(argv: list[str] | None = None) -> int:
    root = DEFAULT_ROOT
    if argv and argv[0] in ("--root", "-r") and len(argv) >= 2:
        root = Path(argv[1])
    elif argv and not argv[0].startswith("-"):
        root = Path(argv[0])

    result = run_demo(root, simulate_interruption=True)
    summary = result["summary"]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not summary["all_verifications_ok"]:
        print("One or more products failed verification", file=sys.stderr)
        return 2
    print(f"\nSuccess receipt: {summary['receipt_id']}")
    print(f"Artifacts: {summary['root']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
