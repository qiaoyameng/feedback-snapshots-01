#!/usr/bin/env python3
"""One-command acceptance check for GSB1109-PERSONAL-62879.

Runs the resumable quoted-CSV scenario suite with the project virtualenv
(pytest is already declared in .feedback/requirements.txt) and streams the
evidence report (actual byte ranges, record order and parsed content).

Usage:
    .venv/bin/python run_gsb1109_62879_checks.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEST_FILE = ROOT / "fsspec" / "tests" / "test_csv_resume.py"


def main() -> int:
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(TEST_FILE),
        "-v",
        "-s",
        "--tb=short",
    ]
    print(f"$ {' '.join(command)}")
    completed = subprocess.run(command, cwd=ROOT, check=False)
    if completed.returncode == 0:
        print("\nGSB1109-PERSONAL-62879 CHECKS: ALL SCENARIOS PASSED")
    else:
        print(
            "\nGSB1109-PERSONAL-62879 CHECKS: FAILURES "
            f"(pytest exit code {completed.returncode})"
        )
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
