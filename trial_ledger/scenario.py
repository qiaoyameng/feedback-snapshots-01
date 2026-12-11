"""End-to-end narrative scenario for GSB1109-PERSONAL-63106.

The scenario reproduces every beat of the task statement against a real
SQLite database and writes numbered JSON traces (``01-...json`` ...
``15-...json``), mirroring the acceptance scenario shape used by this task
family. It is also the executable specification exercised by the test suite.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .service import TrialLedger
from .store import REQUIRED_AREAS, TRIAL_NAME

REPO_ROOT = Path(__file__).resolve().parent.parent
CYCLE = "night-20261212"
PRIOR_CYCLE = "2026-11"

TRIAL_RUN_MAIN = "TR-NIGHT-0001"
TRIAL_RUN_DEAD = "TR-NIGHT-DEAD-0000"
TRIAL_RUN_DECOY = "TR-NIGHT-0002"
TRIAL_RUN_INTERRUPT = "TR-NIGHT-INTERRUPT"

INPUT_A = "IN-NIGHT-A"
INPUT_B_TEMP = "IN-NIGHT-B-TEMP"
INPUT_B_FINAL = "IN-NIGHT-B-FINAL"
INPUT_A_DECOY = "IN-NIGHT-A-DECOY"
INPUT_PRIOR_A = "IN-202611-A"
INPUT_PRIOR_B = "IN-202611-B"


def seed_initial_state(ledger: TrialLedger) -> dict[str, Any]:
    """Create the exact starting world described by the prompt.

    The formal publication already carries the old edition total 6 (a fully
    signed prior cycle). The current night cycle has a durable completed trial
    with A = 3 (checked and signed), while B only has a provisional trial
    value 4 and no sign-off. A previous trial process is recorded as exited.
    """
    ledger.mark_scenario()
    # ---- Prior official issue: A=2 + B=4 = formal total 6 ----------------
    ledger.receive_input(
        PRIOR_CYCLE,
        "A",
        [{"line_no": 1, "segment_ref": "A-OLD-SEG-1", "metric": "片区汇总", "amount": 2}],
        input_id=INPUT_PRIOR_A,
        source_ref="PRIOR-CYCLE-A",
        received_at="2026-11-02T09:00:00Z",
        note="上一周期 A 片区已签收输入",
    )
    ledger.receive_input(
        PRIOR_CYCLE,
        "B",
        [{"line_no": 1, "segment_ref": "B-OLD-SEG-1", "metric": "片区汇总", "amount": 4}],
        input_id=INPUT_PRIOR_B,
        source_ref="PRIOR-CYCLE-B",
        received_at="2026-11-02T09:05:00Z",
        note="上一周期 B 片区已签收输入",
    )
    ledger.sign_area(
        PRIOR_CYCLE,
        "A",
        2,
        signed_by="张工",
        input_id=INPUT_PRIOR_A,
        signoff_id="SIGN-202611-A",
        document_no="SIGN-A-2026-1101",
        signed_at="2026-11-03T10:00:00Z",
    )
    ledger.sign_area(
        PRIOR_CYCLE,
        "B",
        4,
        signed_by="李工",
        input_id=INPUT_PRIOR_B,
        signoff_id="SIGN-202611-B",
        document_no="SIGN-B-2026-1102",
        signed_at="2026-11-03T10:30:00Z",
    )
    prior_release = ledger.publish_formal(
        PRIOR_CYCLE,
        published_by="formal-job",
        published_at="2026-11-05T10:00:00Z",
    )

    # ---- Current night cycle: A received + checked + signed as 3 ----------
    ledger.receive_input(
        CYCLE,
        "A",
        [
            {"line_no": 1, "segment_ref": "A-SEG-01", "metric": "片区实收", "amount": 2},
            {"line_no": 2, "segment_ref": "A-SEG-02", "metric": "片区实收", "amount": 1},
        ],
        input_id=INPUT_A,
        source_ref="NIGHT-RECEIPT-A-20261212",
        received_at="2026-12-12T01:00:00Z",
        note="A 片区夜间已收到的两条明细，覆盖不变",
    )
    ledger.receive_input(
        CYCLE,
        "B",
        [
            {
                "line_no": 1,
                "segment_ref": "B-TEMP-SEG-04",
                "metric": "临时估算",
                "amount": 4,
            }
        ],
        input_id=INPUT_B_TEMP,
        source_kind="manual",
        source_ref="NIGHT-TEMP-B-04",
        received_at="2026-12-12T01:05:00Z",
        note="B 侧临时试算值 4，尚未签收，不得进入正式汇总",
    )

    ledger.start_trial(
        TRIAL_NAME,
        CYCLE,
        run_id=TRIAL_RUN_MAIN,
        pid=79001,
        created_at="2026-12-12T01:15:00Z",
        note="夜间分析主试算（A=3 可读）",
    )
    ledger.record_check(
        CYCLE,
        "A",
        INPUT_A,
        checker="night-checker",
        checked_at="2026-12-12T01:18:00Z",
        run_id=TRIAL_RUN_MAIN,
        detail={"coverage": {"lines": 2, "areas": 1, "segments": 2}, "result": 3},
    )
    ledger.complete_trial(
        TRIAL_RUN_MAIN,
        {
            "A": {"input_id": INPUT_A, "check": True, "checked_at": "2026-12-12T01:20:00Z"},
            "B": {"input_id": INPUT_B_TEMP},
        },
        completed_at="2026-12-12T01:20:00Z",
    )
    ledger.sign_area(
        CYCLE,
        "A",
        3,
        signed_by="张工",
        input_id=INPUT_A,
        signoff_id="SIGN-NIGHT-A",
        document_no="SIGN-A-202612-01",
        signed_at="2026-12-12T01:25:00Z",
        note="A 签收值与核对结果、原输入一致",
    )

    # ---- The earlier trial process that exited (no surviving output) -----
    ledger.start_trial(
        TRIAL_NAME,
        CYCLE,
        run_id=TRIAL_RUN_DEAD,
        pid=78990,
        created_at="2026-12-12T00:40:00Z",
        note="曾有一次试算进程退出",
    )
    ledger.mark_trial_exited(
        TRIAL_RUN_DEAD,
        reason="trial process exited; partial run produced no committed output",
        at="2026-12-12T00:42:00Z",
    )

    return {
        "cycle_id": CYCLE,
        "prior_cycle_id": PRIOR_CYCLE,
        "old_formal_total": prior_release["total"],
        "old_formal_edition": prior_release["edition"],
        "main_trial_run_id": TRIAL_RUN_MAIN,
        "dead_trial_run_id": TRIAL_RUN_DEAD,
        "input_a": INPUT_A,
        "input_b_temp": INPUT_B_TEMP,
        "required_areas": list(REQUIRED_AREAS),
    }


def _cli_environment() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing if existing else "")
    return env


def _run_cli_json(db_path: Path, args: list[str]) -> tuple[dict[str, Any], int]:
    command = [
        sys.executable,
        "-m",
        "trial_ledger",
        "--db",
        str(db_path),
        *args,
    ]
    completed = subprocess.run(
        command,
        cwd=str(REPO_ROOT),
        env=_cli_environment(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        payload = {
            "ok": False,
            "stdout": completed.stdout.strip(),
            "stderr": completed.stderr.strip(),
        }
    return payload, completed.returncode


def _crash_trial_child(db_path: Path, run_id: str, started_at: str) -> dict[str, Any]:
    code = (
        "import os, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "from trial_ledger import TrialLedger; "
        f"db = {str(db_path)!r}; "
        "tl = TrialLedger(db); "
        f"tl.start_trial('{TRIAL_NAME}', {CYCLE!r}, run_id={run_id!r}, "
        f"pid=os.getpid(), created_at={started_at!r}); "
        "print('trial-started')"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=_cli_environment(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"crash-simulation child failed: rc={completed.returncode} "
            f"stderr={completed.stderr}"
        )
    return {
        "returncode": completed.returncode,
        "stdout": completed.stdout.strip(),
        "run_id": run_id,
        "note": "process exited without completing the trial; the running row is durable",
    }


def _area_result(view: dict[str, Any], run_id: str, area_code: str) -> dict[str, Any]:
    run = next(run for run in view["runs"] if run["run_id"] == run_id)
    return next(result for result in run["results"] if result["area_code"] == area_code)


def run_scenario(
    *,
    db_path: str | os.PathLike[str] | None = None,
    out_dir: str | os.PathLike[str] | None = None,
    workdir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    if db_path is None:
        workdir_path = Path(workdir) if workdir is not None else Path(
            tempfile.mkdtemp(prefix="gsb63106-demo.")
        )
        workdir_path.mkdir(parents=True, exist_ok=True)
        db_path = workdir_path / "ledger.sqlite3"
        out_path = Path(out_dir) if out_dir is not None else workdir_path / "out"
    else:
        db_path = Path(db_path)
        workdir_path = Path(workdir) if workdir is not None else db_path.parent
        out_path = Path(out_dir) if out_dir is not None else workdir_path / "out"
    out_path.mkdir(parents=True, exist_ok=True)

    trace_files: list[str] = []
    step_counter = 0

    def record(name: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal step_counter
        step_counter += 1
        clean_name = re.sub(r"^\d{2}-", "", name)
        path = out_path / f"{step_counter:02d}-{clean_name}.json"
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        trace_files.append(str(path))
        return payload

    def record_cli(name: str, args: list[str]) -> dict[str, Any]:
        payload, returncode = _run_cli_json(db_path, args)
        return record(name, {**payload, "exit_code": returncode})

    ledger = TrialLedger(db_path)

    # 01 - seed the initial world (formal 6, A=3 readable, B temp 4 unsigned)
    seed = seed_initial_state(ledger)
    record("01-seed-initial", {"ok": True, "seed": seed})

    # 02 - night analysis trial reader sees A=3 and B unconfirmed
    view_initial = ledger.night_view(CYCLE)
    record("02-trial-view-initial", {"ok": True, "view": view_initial})

    # 03 - current formal publication is still the old edition total 6
    record_cli("03-formal-initial", ["formal", "--history"])

    # 04 - a running formal job must be blocked: B temp 4 is not confirmation
    guard = ledger.run_formal_job(CYCLE, job_id="JOB-INCIDENT-GUARD")
    record(
        "04-incident-guard-blocked",
        {
            "ok": guard["status"] == "blocked",
            "job": guard,
            "current_formal_total": ledger.current_formal()["total"],
            "assertion": "no release with total 7 (3 + provisional 4) is created",
        },
    )

    # 05 - simulate a trial process exit, then reconcile on reopen
    ledger.close()
    crash = _crash_trial_child(db_path, TRIAL_RUN_INTERRUPT, "2026-12-12T02:00:00Z")
    ledger = TrialLedger(db_path)
    reconciled = ledger.recover_interrupted(CYCLE, at="2026-12-12T02:05:00Z")
    surviving = ledger.get_trial_run(TRIAL_RUN_MAIN)
    record(
        "05-trial-process-exit",
        {
            "ok": True,
            "crash_child": crash,
            "reconciled_runs": reconciled,
            "surviving_main_trial": {
                "run_id": surviving["run_id"],
                "status": surviving["status"],
                "results": surviving["results"],
            },
        },
    )

    # 06 - state after interruption: A=3 still queryable, B unconfirmed, formal 6
    view_after = ledger.night_view(CYCLE)
    a_initial = _area_result(view_initial, TRIAL_RUN_MAIN, "A")
    b_initial = _area_result(view_initial, TRIAL_RUN_MAIN, "B")
    a_after = _area_result(view_after, TRIAL_RUN_MAIN, "A")
    b_after = _area_result(view_after, TRIAL_RUN_MAIN, "B")
    point_in_time = {
        "initial_a_readable_value_3": a_initial["value"] == 3,
        "initial_b_temp_4_unconfirmed": (
            b_initial["value"] == 4
            and b_initial["confirmation"]["status"] == "unconfirmed"
        ),
        "after_interruption_a_still_3": a_after["value"] == 3,
        "after_interruption_b_still_unconfirmed": (
            b_after["confirmation"]["status"] == "unconfirmed"
        ),
        "formal_still_6_after_interruption": ledger.current_formal()["total"] == 6,
    }
    record(
        "06-state-after-interruption",
        {
            "ok": all(point_in_time.values()),
            "point_in_time": point_in_time,
            "cycle_id": CYCLE,
            "runs": [
                {
                    "run_id": run["run_id"],
                    "name": run["name"],
                    "status": run["status"],
                    "results": run["results"],
                }
                for run in view_after["runs"]
            ],
            "gate": view_after["gate"],
            "current_formal": ledger.current_formal(),
        },
    )

    # 07 - B later signs the confirmed value 5 (final input, not temp 4)
    b_final_input = ledger.receive_input(
        CYCLE,
        "B",
        [
            {
                "line_no": 1,
                "segment_ref": "B-FINAL-01",
                "metric": "复核确签",
                "amount": 5,
            }
        ],
        input_id=INPUT_B_FINAL,
        source_kind="final",
        source_ref="B-SIGN-REQUEST-5",
        received_at="2026-12-12T03:00:00Z",
        note="B 复核后确签 5；临时 4 作废，A 的覆盖与原输入不变",
    )
    b_signoff = ledger.sign_area(
        CYCLE,
        "B",
        5,
        signed_by="李工",
        input_id=INPUT_B_FINAL,
        signoff_id="SIGN-NIGHT-B",
        document_no="SIGN-B-202612-02",
        signed_at="2026-12-12T03:10:00Z",
        note="B 后来确签值 5",
    )
    record(
        "07-b-signs-5",
        {"ok": True, "b_final_input": b_final_input, "b_signoff": b_signoff},
    )

    # 08 - recovery reuses the A check and completes only the missing B gate;
    #      the formal release moves exactly once 6 -> 8
    a_check_reuse = ledger.record_check(
        CYCLE,
        "A",
        INPUT_A,
        checker="night-checker",
        checked_at="2026-12-12T03:20:00Z",
    )
    recovery = ledger.recover(CYCLE, at="2026-12-12T03:21:00Z")
    record(
        "08-recover-publishes-8",
        {
            "ok": recovery["published"]
            and recovery["publication"]["total"] == 8,
            "a_check_reuse": {
                "check_id": a_check_reuse["check_id"],
                "reused": a_check_reuse["reused"],
                "result_value": a_check_reuse["result_value"],
            },
            "recovery": recovery,
        },
    )

    # 09 - release/change history shows 6 then 8 and one transition
    record_cli("09-formal-history-6-to-8", ["formal", "--history"])

    # 10 - a second trial with the same name but A output 7 must be a distinct run
    decoy_input = ledger.receive_input(
        CYCLE,
        "A",
        [
            {"line_no": 1, "segment_ref": "A-DECOY-01", "metric": "其他试算", "amount": 4},
            {"line_no": 2, "segment_ref": "A-DECOY-02", "metric": "其他试算", "amount": 3},
        ],
        input_id=INPUT_A_DECOY,
        source_ref="OTHER-NIGHT-TRIAL-A-7",
        received_at="2026-12-12T04:00:00Z",
        note="另一份同名试算，A 出件 7，输入与主试算不同",
    )
    decoy_run = ledger.run_trial(
        TRIAL_NAME,
        CYCLE,
        {"A": {"input_id": INPUT_A_DECOY}},
        run_id=TRIAL_RUN_DECOY,
        pid=79102,
        created_at="2026-12-12T04:05:00Z",
        completed_at="2026-12-12T04:06:00Z",
        note="同名不同运行：A=7",
    )
    same_name_runs = ledger.list_trial_runs(name=TRIAL_NAME, cycle_id=CYCLE)
    record(
        "10-decoy-same-name-a7",
        {
            "ok": True,
            "decoy_input": decoy_input,
            "decoy_run": decoy_run,
            "same_name_runs": [
                {
                    "run_id": run["run_id"],
                    "name": run["name"],
                    "status": run["status"],
                    "created_at": run["created_at"],
                    "results": run["results"],
                }
                for run in same_name_runs
            ],
            "reader_hint": "distinguish trials by run_id + created_at + input hash",
        },
    )

    # 11 - the current formal must stay 8 and never borrow the A=7 trial
    decoy_job = ledger.run_formal_job(CYCLE, job_id="JOB-AFTER-DECOY")
    current = ledger.current_formal()
    component_hashes = {c["input_hash"] for c in current["summary"]["components"]}
    record(
        "11-formal-no-borrow",
        {
            "ok": decoy_job["status"] == "published"
            and decoy_job["release"]["already_published"]
            and current["total"] == 8,
            "job": {
                "job_id": decoy_job["job_id"],
                "status": decoy_job["status"],
                "release_id": decoy_job["release"]["release_id"],
                "edition": decoy_job["release"]["edition"],
                "total": decoy_job["release"]["total"],
                "already_published": decoy_job["release"]["already_published"],
            },
            "formal_component_input_hashes": sorted(component_hashes),
            "decoy_input_hash": decoy_input["payload_hash"],
            "borrowed_decoy": decoy_input["payload_hash"] in component_hashes,
        },
    )

    # 12 - both actual artifacts (A=3 trial output and formal 8) trace to inputs
    formal_id = current["release_id"]
    trace_trial = ledger.trace_trial_result(TRIAL_RUN_MAIN, "A")
    trace_formal = ledger.trace_formal_release(formal_id)
    record(
        "12-provenance",
        {
            "ok": True,
            "trial_output_a3": trace_trial,
            "formal_publication_8": trace_formal,
        },
    )

    # 13 - reopen the database in a fresh process and read history
    ledger.close()
    record_cli("13-reopen-cli-history", ["formal", "--history"])

    # 14 - recovery after reopen is idempotent: no second 6 -> 8 change
    record_cli("14-reopen-recover-idempotent", ["recover", "--cycle", CYCLE])

    # 15 - built-in acceptance verification through the CLI
    verify_payload, verify_rc = _run_cli_json(db_path, ["verify"])
    record("15-verify", {**verify_payload, "exit_code": verify_rc})

    # Final in-process confirmation on a freshly opened database handle.
    reopened = TrialLedger(db_path)
    checks = reopened.verify()
    history = reopened.formal_history()
    transitions = reopened.formal_transitions()
    all_passed = all(check["passed"] for check in checks)
    invariants = {
        "formal_totals": [r["total"] for r in history["releases"]],
        "formal_editions": [r["edition"] for r in history["releases"]],
        "transitions": transitions,
        "transition_6_to_8_count": sum(
            1
            for t in transitions
            if t["from_total"] == 6 and t["to_total"] == 8
        ),
        "current_formal_total": reopened.current_formal()["total"],
        "same_name_trial_run_ids": [
            r["run_id"]
            for r in reopened.list_trial_runs(name=TRIAL_NAME, cycle_id=CYCLE)
        ],
        "point_in_time": point_in_time,
        "cli_verify_exit_code": verify_rc,
        "cli_verify_ok": bool(verify_payload.get("ok")),
        "narrative_checks_passed": all_passed,
        "checks_total": len(checks),
        "checks_failed": [c["name"] for c in checks if not c["passed"]],
        "trace_files": trace_files,
    }
    scenario_ok = (
        all_passed
        and invariants["formal_totals"] == [6, 8]
        and invariants["transition_6_to_8_count"] == 1
        and invariants["current_formal_total"] == 8
        and all(point_in_time.values())
        and verify_rc == 0
    )
    summary = {
        "ok": scenario_ok,
        "scenario_id": "GSB1109-PERSONAL-63106",
        "db_path": str(db_path),
        "out_dir": str(out_path),
        "invariants": invariants,
        "checks": checks,
    }
    (out_path / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    reopened.close()
    return summary


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="trial_ledger.scenario",
        description="Run the GSB1109-PERSONAL-63106 narrative scenario",
    )
    parser.add_argument("--db", dest="db_path", default=None)
    parser.add_argument("--out", dest="out_dir", default=None)
    parser.add_argument("--workdir", dest="workdir", default=None)
    args = parser.parse_args(argv)
    summary = run_scenario(
        db_path=args.db_path, out_dir=args.out_dir, workdir=args.workdir
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
