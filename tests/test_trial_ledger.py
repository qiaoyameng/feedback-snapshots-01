"""Acceptance tests for the GSB1109-PERSONAL-63106 trial/formal ledger.

These tests encode every guarantee in the task narrative:

* trial A=3 is readable while B's temporary 4 stays unconfirmed and formal is 6;
* an interrupted/exited trial process leaves completed outputs durable;
* formal publication is gated on both A and B sign-offs and never consumes
  provisional trial values;
* B later signs 5 while A's inputs/coverage are unchanged and A's check is
  reused; the new formal total is exactly 8;
* an equal-named trial with A=7 is a distinct run and is never borrowed;
* recovery only completes the missing B sign-off; both artifacts and their
  inputs are traceable;
* reopening the database and re-running recovery produces exactly one
  6 -> 8 release transition.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from trial_ledger import (
    REQUIRED_AREAS,
    TRIAL_NAME,
    SignoffRequiredError,
    TrialLedger,
    run_scenario,
    seed_initial_state,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CYCLE = "night-20261212"


@pytest.fixture()
def ledger(tmp_path: Path) -> TrialLedger:
    db = tmp_path / "ledger.sqlite3"
    tl = TrialLedger(db)
    yield tl
    tl.close()


def _seed(ledger: TrialLedger) -> dict:
    return seed_initial_state(ledger)


# --------------------------------------------------------------------------- #
# Initial state from the narrative
# --------------------------------------------------------------------------- #
def test_seed_matches_initial_narrative(ledger: TrialLedger) -> None:
    seed = _seed(ledger)
    assert seed["old_formal_total"] == 6
    assert seed["old_formal_edition"] == 1

    received = ledger.list_inputs(cycle_id=CYCLE)
    areas = {item["area_code"]: item for item in received}
    assert set(areas) == {"A", "B"}
    assert areas["A"]["total_value"] == 3
    assert areas["B"]["total_value"] == 4
    assert ledger.list_inputs(cycle_id=CYCLE, area_code="A")[0]["input_id"] == (
        "IN-NIGHT-A"
    )

    current = ledger.current_formal()
    assert current is not None
    assert current["total"] == 6

    view = ledger.night_view(CYCLE)
    main_run = next(r for r in view["runs"] if r["run_id"] == "TR-NIGHT-0001")
    a_result = next(r for r in main_run["results"] if r["area_code"] == "A")
    b_result = next(r for r in main_run["results"] if r["area_code"] == "B")

    assert a_result["value"] == 3
    assert b_result["value"] == 4
    assert b_result["confirmation"]["status"] == "unconfirmed"
    assert a_result["confirmation"]["status"] == "signed"
    assert a_result["confirmation"]["value"] == 3

    assert view["gate"]["missing"] == ["B"]
    assert view["gate"]["ready"] is False

    history = ledger.formal_history()
    assert [r["total"] for r in history["releases"]] == [6]


def test_formal_job_blocked_while_b_unsigned_and_no_seven_release(
    ledger: TrialLedger,
) -> None:
    _seed(ledger)
    job = ledger.run_formal_job(CYCLE, job_id="JOB-TEST-GUARD")
    assert job["status"] == "blocked"
    assert job["missing"] == ["B"]
    assert job["used_trial_data"] is False

    with pytest.raises(SignoffRequiredError) as excinfo:
        ledger.publish_formal(CYCLE)
    assert excinfo.value.missing == ["B"]

    # The wrong aggregate 3 + provisional 4 = 7 must never become a release.
    totals = [r["total"] for r in ledger.formal_history()["releases"]]
    assert totals == [6]
    assert 7 not in totals

    blocked = ledger.operations("publish_blocked")
    assert blocked and blocked[0]["result"] == "blocked"
    detail = blocked[0]["detail"]
    assert detail["missing"] == ["B"]
    assert detail["trial_provisional_values"]["B"][0]["value"] == 4


# --------------------------------------------------------------------------- #
# Process exit / restart durability
# --------------------------------------------------------------------------- #
def test_exited_trial_process_reconciled_but_completed_a3_survives(
    tmp_path: Path,
) -> None:
    db = tmp_path / "restart.sqlite3"
    first = TrialLedger(db)
    _seed(first)
    first.start_trial(
        TRIAL_NAME,
        CYCLE,
        run_id="TR-LIVE-CRASH",
        created_at="2026-12-12T02:00:00Z",
    )
    first.close()  # process/connection gone while the run is still 'running'

    reopened = TrialLedger(db)
    reconciled = reopened.recover_interrupted(CYCLE)
    assert "TR-LIVE-CRASH" in reconciled
    assert reopened.get_trial_run("TR-LIVE-CRASH")["status"] == "exited"

    main_run = reopened.get_trial_run("TR-NIGHT-0001")
    assert main_run["status"] == "completed"
    a_value = next(r for r in main_run["results"] if r["area_code"] == "A")["value"]
    assert a_value == 3
    reopened.close()


def test_cli_subprocess_reopen_and_verify(tmp_path: Path) -> None:
    db = tmp_path / "cli.sqlite3"
    tl = TrialLedger(db)
    tl.close()  # empty initialized database: generic integrity checks only

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-m", "trial_ledger", "--db", str(db), "verify"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert all(check["passed"] for check in payload["checks"])


def test_cli_main_drives_block_then_sign_then_publish(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from trial_ledger.cli import main

    db = tmp_path / "cli-main.sqlite3"
    db_arg = ["--db", str(db)]

    assert main([*db_arg, "seed"]) == 0
    seed_payload = json.loads(capsys.readouterr().out)
    assert seed_payload["ok"] is True
    assert seed_payload["seed"]["old_formal_total"] == 6

    # Before B signs, the CLI publish is a gate error with exit code 2.
    assert main([*db_arg, "publish", "--cycle", CYCLE]) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["ok"] is False
    assert blocked["error"]["missing"] == ["B"]

    assert (
        main(
            [
                *db_arg,
                "receive-input",
                "--cycle",
                CYCLE,
                "--area",
                "B",
                "--input-id",
                "IN-B-CLI",
                "--lines-json",
                '[{"line_no": 1, "amount": 5}]',
            ]
        )
        == 0
    )
    capsys.readouterr()  # drain receive-input output
    assert main(
        [
            *db_arg,
            "sign",
            "--cycle",
            CYCLE,
            "--area",
            "B",
            "--value",
            "5",
            "--input-id",
            "IN-B-CLI",
            "--by",
            "李工",
            "--signoff-id",
            "SIGN-B-CLI",
        ]
    ) == 0
    sign_payload = json.loads(capsys.readouterr().out)
    assert sign_payload["signoff"]["value"] == 5

    assert main([*db_arg, "publish", "--cycle", CYCLE]) == 0
    published = json.loads(capsys.readouterr().out)
    assert published["release"]["total"] == 8

    assert main([*db_arg, "formal", "--history"]) == 0
    history_payload = json.loads(capsys.readouterr().out)
    assert [r["total"] for r in history_payload["history"]["releases"]] == [6, 8]
    assert len(history_payload["transitions"]) == 1

    assert main([*db_arg, "trials", "--name", TRIAL_NAME, "--cycle", CYCLE]) == 0
    trials_payload = json.loads(capsys.readouterr().out)
    assert any(r["run_id"] == "TR-NIGHT-0001" for r in trials_payload["runs"])


# --------------------------------------------------------------------------- #
# B signs 5; recovery reuses A; formal becomes exactly 8 once
# --------------------------------------------------------------------------- #
def test_b_signs_five_and_recovery_publishes_eight_once(ledger: TrialLedger) -> None:
    _seed(ledger)

    b_input = ledger.receive_input(
        CYCLE,
        "B",
        [{"line_no": 1, "segment_ref": "B-FINAL", "metric": "确签", "amount": 5}],
        input_id="IN-NIGHT-B-FINAL",
        source_kind="final",
        received_at="2026-12-12T03:00:00Z",
    )
    assert b_input["total_value"] == 5
    b_signoff = ledger.sign_area(
        CYCLE,
        "B",
        5,
        signed_by="李工",
        input_id="IN-NIGHT-B-FINAL",
        signoff_id="SIGN-NIGHT-B",
        document_no="SIGN-B-202612-02",
        signed_at="2026-12-12T03:10:00Z",
    )
    assert b_signoff["value"] == 5
    assert b_signoff["reused"] is False

    # Re-checking unchanged A input reuses the original verification record.
    a_check = ledger.record_check(
        CYCLE, "A", "IN-NIGHT-A", checked_at="2026-12-12T03:20:00Z"
    )
    assert a_check["reused"] is True
    assert a_check["check_id"] == "CHK-A-bf148fd1af"

    recovery = ledger.recover(CYCLE, at="2026-12-12T03:21:00Z")
    assert recovery["missing_signoffs"] == []
    assert recovery["published"] is True
    publication = recovery["publication"]
    assert publication["total"] == 8
    assert publication["already_published"] is False
    assert publication["transition"] == {
        "kind": "transition",
        "from_release_id": 1,
        "from_total": 6,
        "to_release_id": 2,
        "to_total": 8,
    }

    # A's signed value and original input are unchanged.
    a_signoff = ledger.get_signoff("SIGN-NIGHT-A")
    a_bundle = ledger.get_input("IN-NIGHT-A")
    assert a_signoff["value"] == 3
    assert a_bundle["total_value"] == 3
    assert a_signoff["input_hash"] == a_bundle["payload_hash"]

    history = ledger.formal_history()
    assert [r["total"] for r in history["releases"]] == [6, 8]
    transitions = ledger.formal_transitions()
    assert [(t["from_total"], t["to_total"]) for t in transitions] == [(6, 8)]

    # Repeated recovery / publication is idempotent: no extra edition/change.
    again = ledger.recover(CYCLE, at="2026-12-12T03:30:00Z")
    assert again["publication"]["already_published"] is True
    job_again = ledger.run_formal_job(CYCLE, job_id="JOB-RERUN")
    assert job_again["status"] == "published"
    assert job_again["release"]["already_published"] is True

    history2 = ledger.formal_history()
    assert [r["total"] for r in history2["releases"]] == [6, 8]
    assert len(ledger.formal_transitions()) == 1


def test_signoff_repeat_is_idempotent_and_conflicting_value_rejected(
    ledger: TrialLedger,
) -> None:
    _seed(ledger)
    ledger.receive_input(
        CYCLE, "B", [{"amount": 5}], input_id="IN-B5", received_at="2026-12-12T03:00:00Z"
    )
    first = ledger.sign_area(
        CYCLE, "B", 5, signed_by="李工", input_id="IN-B5", signoff_id="SIGN-B-X"
    )
    second = ledger.sign_area(
        CYCLE, "B", 5, signed_by="李工", input_id="IN-B5", signoff_id="SIGN-B-X"
    )
    assert first["reused"] is False
    assert second["reused"] is True

    ledger.receive_input(
        CYCLE, "B", [{"amount": 9}], input_id="IN-B9", received_at="2026-12-12T04:00:00Z"
    )
    with pytest.raises(Exception):
        ledger.sign_area(
            CYCLE, "B", 9, signed_by="李工", input_id="IN-B9"
        )


# --------------------------------------------------------------------------- #
# Equal-named decoy trial with A=7
# --------------------------------------------------------------------------- #
def test_same_name_decoy_a7_is_distinct_and_never_borrowed(
    ledger: TrialLedger,
) -> None:
    _seed(ledger)
    ledger.receive_input(
        CYCLE,
        "B",
        [{"amount": 5}],
        input_id="IN-NIGHT-B-FINAL",
        source_kind="final",
        received_at="2026-12-12T03:00:00Z",
    )
    ledger.sign_area(
        CYCLE, "B", 5, signed_by="李工", input_id="IN-NIGHT-B-FINAL"
    )
    ledger.publish_formal(CYCLE)

    decoy_input = ledger.receive_input(
        CYCLE,
        "A",
        [{"amount": 4}, {"amount": 3}],
        input_id="IN-NIGHT-A-DECOY",
        source_ref="OTHER-TRIAL-A-7",
        received_at="2026-12-12T04:00:00Z",
    )
    decoy_run = ledger.run_trial(
        TRIAL_NAME,
        CYCLE,
        {"A": {"input_id": "IN-NIGHT-A-DECOY"}},
        run_id="TR-NIGHT-0002",
        created_at="2026-12-12T04:05:00Z",
        completed_at="2026-12-12T04:06:00Z",
    )
    decoy_a = next(r for r in decoy_run["results"] if r["area_code"] == "A")
    assert decoy_a["value"] == 7

    same_name = ledger.list_trial_runs(name=TRIAL_NAME, cycle_id=CYCLE)
    identities = {(r["run_id"], r["created_at"]) for r in same_name}
    assert len({r["run_id"] for r in same_name}) == len(same_name)
    assert {"TR-NIGHT-0001", "TR-NIGHT-0002"} <= {r["run_id"] for r in same_name}
    assert identities  # readers can distinguish by run id + timestamp

    current = ledger.current_formal()
    assert current["total"] == 8
    component_hashes = {c["input_hash"] for c in current["summary"]["components"]}
    assert decoy_input["payload_hash"] not in component_hashes
    assert {c["area_code"]: c["value"] for c in current["summary"]["components"]} == {
        "A": 3,
        "B": 5,
    }

    # The decoy trial did not create or alter any A sign-off.
    a_signoffs = ledger.active_signoffs(CYCLE)
    assert set(a_signoffs) == set(REQUIRED_AREAS)
    assert a_signoffs["A"]["value"] == 3
    assert a_signoffs["A"]["input_id"] == "IN-NIGHT-A"


# --------------------------------------------------------------------------- #
# Provenance / traceability
# --------------------------------------------------------------------------- #
def test_both_artifacts_and_their_inputs_are_traceable(ledger: TrialLedger) -> None:
    _seed(ledger)
    ledger.receive_input(CYCLE, "B", [{"amount": 5}], input_id="IN-B5")
    ledger.sign_area(CYCLE, "B", 5, signed_by="李工", input_id="IN-B5")
    release = ledger.publish_formal(CYCLE)

    trial_trace = ledger.trace_trial_result("TR-NIGHT-0001", "A")
    assert trial_trace["result"]["value"] == 3
    assert trial_trace["input"]["input_id"] == "IN-NIGHT-A"
    assert [line["amount"] for line in trial_trace["input"]["lines"]] == [2, 1]
    assert trial_trace["check"]["result_value"] == 3

    formal_trace = ledger.trace_formal_release(release["release_id"])
    assert formal_trace["release"]["total"] == 8
    by_area = {c["area_code"]: c for c in formal_trace["components"]}
    assert by_area["A"]["value"] == 3
    assert by_area["B"]["value"] == 5
    assert [line["amount"] for line in by_area["A"]["input"]["lines"]] == [2, 1]
    assert [line["amount"] for line in by_area["B"]["input"]["lines"]] == [5]

    artifact = ledger.get_artifact("ART-FORMAL-2")
    assert artifact is not None
    assert ledger.trace_artifact("ART-TR-TR-NIGHT-0001-A")["result"]["value"] == 3
    assert ledger.trace_artifact(artifact["artifact_id"])["release"]["total"] == 8


# --------------------------------------------------------------------------- #
# Full scenario driver with numbered traces
# --------------------------------------------------------------------------- #
def test_full_scenario_produces_green_traces(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    summary = run_scenario(db_path=tmp_path / "ledger.sqlite3", out_dir=out_dir)

    assert summary["ok"] is True, summary["invariants"]["checks_failed"]
    inv = summary["invariants"]
    assert inv["formal_totals"] == [6, 8]
    assert inv["transition_6_to_8_count"] == 1
    assert inv["current_formal_total"] == 8
    assert inv["cli_verify_exit_code"] == 0
    assert inv["point_in_time"] == {
        "initial_a_readable_value_3": True,
        "initial_b_temp_4_unconfirmed": True,
        "after_interruption_a_still_3": True,
        "after_interruption_b_still_unconfirmed": True,
        "formal_still_6_after_interruption": True,
    }

    trace_names = sorted(p.name for p in out_dir.glob("*.json"))
    expected = [
        "01-seed-initial.json",
        "02-trial-view-initial.json",
        "03-formal-initial.json",
        "04-incident-guard-blocked.json",
        "05-trial-process-exit.json",
        "06-state-after-interruption.json",
        "07-b-signs-5.json",
        "08-recover-publishes-8.json",
        "09-formal-history-6-to-8.json",
        "10-decoy-same-name-a7.json",
        "11-formal-no-borrow.json",
        "12-provenance.json",
        "13-reopen-cli-history.json",
        "14-reopen-recover-idempotent.json",
        "15-verify.json",
        "summary.json",
    ]
    assert trace_names == expected

    view02 = json.loads((out_dir / "02-trial-view-initial.json").read_text())
    b02 = next(
        r
        for run in view02["view"]["runs"]
        if run["run_id"] == "TR-NIGHT-0001"
        for r in run["results"]
        if r["area_code"] == "B"
    )
    assert b02["value"] == 4 and b02["confirmation"]["status"] == "unconfirmed"

    verify15 = json.loads((out_dir / "15-verify.json").read_text())
    assert verify15["exit_code"] == 0 and verify15["ok"] is True
    assert all(check["passed"] for check in verify15["checks"])

    reopen13 = json.loads((out_dir / "13-reopen-cli-history.json").read_text())
    assert [r["total"] for r in reopen13["history"]["releases"]] == [6, 8]
    assert len(reopen13["transitions"]) == 1

    recover14 = json.loads((out_dir / "14-reopen-recover-idempotent.json").read_text())
    assert recover14["recovery"]["publication"]["already_published"] is True


def test_verify_is_all_green_on_scenario_database(tmp_path: Path) -> None:
    db = tmp_path / "scenario.db"
    run_scenario(db_path=db, out_dir=tmp_path / "traces")
    tl = TrialLedger(db)
    checks = tl.verify()
    failed = [c["name"] for c in checks if not c["passed"]]
    assert failed == []
    tl.close()
