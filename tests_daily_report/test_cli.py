"""CLI smoke tests."""

from __future__ import annotations

from daily_report.cli import main


def test_cli_scenario_command(capsys) -> None:
    exit_code = main(["scenario"])
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "ALL CHECKS PASSED (20/20)" in out


def test_cli_bench_small(capsys) -> None:
    exit_code = main(
        [
            "bench",
            "--segments",
            "4000",
            "--days",
            "10",
            "--devices",
            "4",
            "--backend",
            "memory",
        ]
    )
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "RESULT: PASS" in out
    assert "ratio < 10%:             PASS" in out
