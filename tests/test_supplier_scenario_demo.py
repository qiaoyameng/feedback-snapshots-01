"""Verify the runnable demos: the CLI scenario and the real-crash example."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_SCRIPT = REPO_ROOT / "examples" / "run_supplier_scenario.py"


def test_cli_scenario_command(tmp_path):
    workdir = tmp_path / "cli-scenario"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "supplier_batch",
            "scenario",
            "--workdir",
            str(workdir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "全部检查通过" in completed.stdout
    assert "v2/A 复用 v1/A" in completed.stdout
    assert "digest_mismatch" in completed.stdout
    assert "面议" in completed.stdout


def test_real_subprocess_crash_restart_example(tmp_path):
    workdir = tmp_path / "real-crash"
    completed = subprocess.run(
        [sys.executable, str(EXAMPLE_SCRIPT), "--workdir", str(workdir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert "phase1 exit code: 86" in output
    assert "PHASE2_RESULT=PASS" in output
    assert "EXAMPLE_RESULT=PASS" in output
    assert "全部检查通过" in output
    # The crash phase really left durable v1 receipts behind for phase 2.
    db_path = workdir / "state" / "supplier.db"
    assert db_path.exists()
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        versions = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT version FROM sb_receipts WHERE file_id = ?",
                ("SUP-GSB1109-62849",),
            )
        }
        assert versions == {"v1", "v2"}
    finally:
        conn.close()
