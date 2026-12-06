from __future__ import annotations

import json
from pathlib import Path

from daily_report.cli import main as cli_main
from daily_report.mock_transport import SampleTransport


def test_cli_run_writes_separated_reports(tmp_path: Path, capsys) -> None:
    with SampleTransport(scenario="saga-transient", roster="release") as transport:
        workdir = tmp_path / "state"
        rc = cli_main(
            [
                "run",
                "--url",
                transport.base_url,
                "--project",
                "42",
                "--workdir",
                str(workdir),
                "--round-id",
                "cli-run",
                "--per-page",
                "2",
                "--max-attempts",
                "4",
                "--retry-delay",
                "0",
            ]
        )
        out = capsys.readouterr().out
        summary = json.loads(out)

    assert rc == 0
    assert summary["status"] == "completed"
    assert summary["commits_in_round"] == 6

    report_dir = workdir / "reports" / "cli-run"
    report = json.loads((report_dir / "report.json").read_text(encoding="utf-8"))
    labels = {(r["ref_kind"], r["ref_name"]): r["observation_order"]
              for r in report["ref_observations"]}
    assert labels == {("branch", "release"): 1, ("tag", "release"): 2}
    for filename in ("report.json", "commits.csv", "ref_observations.csv", "daily_report.md"):
        assert (report_dir / filename).exists()

    # The report subcommand rebuilds artifacts from the durable store.
    rebuild = tmp_path / "rebuilt"
    rc2 = cli_main([
        "report", "--workdir", str(workdir),
        "--round-id", "cli-run", "--output", str(rebuild),
    ])
    assert rc2 == 0
    assert (rebuild / "ref_observations.csv").exists()
