#!/usr/bin/env python3
"""Persistent end-to-end demo for GSB1109-PERSONAL-62879.

Runs the same two scenarios as ``fsspec/tests/test_csv_resume.py`` but keeps
the local CSV fixture and the versioned receipt ledgers under
``gsb1109_62879_demo/`` so the persisted accounts can be inspected after the
run (for example ``.../ledgers/<path-key>/partition-v1.json``).

Usage:
    .venv/bin/python demo_gsb1109_62879.py
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from fsspec.tests.test_csv_resume import (  # noqa: E402
    run_stop_resume_scenario,
    run_version_switch_scenario,
)


def main() -> int:
    demo_dir = ROOT / "gsb1109_62879_demo"
    shutil.rmtree(demo_dir, ignore_errors=True)
    demo_dir.mkdir(parents=True, exist_ok=True)

    stop_dir = demo_dir / "stop_resume"
    version_dir = demo_dir / "version_switch"
    stop_dir.mkdir(parents=True, exist_ok=True)
    version_dir.mkdir(parents=True, exist_ok=True)

    run_stop_resume_scenario(stop_dir)
    run_version_switch_scenario(version_dir)

    print(f"\nPersistent fixtures and ledgers under: {demo_dir}")
    for path in sorted(demo_dir.rglob("*")):
        if path.is_file():
            print(f"  {path.relative_to(demo_dir)} ({path.stat().st_size} bytes)")
    print("\nGSB1109-PERSONAL-62879 DEMO: ALL SCENARIOS RAN SUCCESSFULLY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
