from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import core

OLD = "2026-12-01T00:00:00Z"
NEW = core.DEFAULT_EFFECTIVE_AT


def _run(db: Path, *args: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-m", "device_merge", *args, "--db", str(db)],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        payload = {"ok": False, "stdout": proc.stdout, "stderr": proc.stderr}
    payload["exit_code"] = proc.returncode
    return payload


def _check(checks: list[dict[str, Any]], name: str, passed: bool, detail: Any) -> None:
    checks.append({"name": name, "passed": bool(passed), "detail": detail})


def _ref_state(live: dict[str, Any], group_code: str) -> dict[str, Any]:
    group = next(item for item in live["groups"] if item["group_code"] == group_code)
    return {
        "devices": [
            {"id": item["id"], "device_no": item["device_no"], "status": item["status"]}
            for item in group["devices"]
        ],
        "references": [
            {
                "ref_type": item["ref_type"],
                "business_ref": item["business_ref"],
                "device_id": item["device_id"],
                "status": item["status"],
            }
            for item in group["references"]
        ],
    }


def run_demo(workdir: Path) -> dict[str, Any]:
    workdir = workdir.expanduser().resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    db = workdir / "device_merge.sqlite"
    out = workdir / "out"
    out.mkdir(parents=True, exist_ok=True)
    checks: list[dict[str, Any]] = []
    artifacts: dict[str, str] = {}

    init = _run(db, "init", "--force")
    _check(checks, "init creates seeded db", init.get("ok"), init.get("database"))
    if not init.get("ok"):
        return {"ok": False, "checks": checks, "artifacts": artifacts}

    initial = _run(db, "preflight")
    core.write_json(out / "01-preflight.json", initial)
    artifacts["initial_preflight"] = str(out / "01-preflight.json")
    by_code = {group["group_code"]: group for group in initial.get("groups", [])}
    _check(
        checks,
        "A blocked with exactly the two conflicting business refs",
        by_code.get("A", {}).get("status") == "blocked_pending_decision"
        and by_code["A"]["acceptance_conflicts"][0]["business_refs"]
        == ["ACC-A-001", "ACC-A-OLD-002"],
        by_code.get("A", {}).get("acceptance_conflicts"),
    )
    _check(
        checks,
        "B ready with non-conflicting maintenance and inspection",
        by_code.get("B", {}).get("status") == "ready"
        and not by_code["B"]["period_conflicts"],
        by_code.get("B", {}).get("findings"),
    )
    _check(
        checks,
        "cross-plant equal display is independent",
        by_code.get("CP-NAME", {}).get("status") == "independent_no_merge",
        by_code.get("CP-NAME", {}).get("findings"),
    )
    _check(
        checks,
        "one-sided mapping stays pending",
        by_code.get("ONE-SIDED", {}).get("status") == "pending_manual_check"
        and by_code["ONE-SIDED"]["mappings"][0]["target_device_no"] is None,
        by_code.get("ONE-SIDED", {}).get("mappings"),
    )

    initial_live = _run(db, "live")
    core.write_json(out / "02-live-initial.json", initial_live)
    artifacts["initial_live"] = str(out / "02-live-initial.json")
    old_a = _ref_state(initial_live, "A")
    old_b = _ref_state(initial_live, "B")

    initial_hist = _run(db, "history", "--as-of", OLD)
    core.write_json(out / "03-history-initial.json", initial_hist)
    artifacts["initial_history"] = str(out / "03-history-initial.json")

    try_unapproved = _run(
        db, "request", "--group", "A", "--approval-ref", "", "--approved-by", "demo"
    )
    _check(
        checks,
        "A refuses apply without retain decision and approval",
        try_unapproved.get("ok") is False,
        try_unapproved.get("error"),
    )

    req_a = _run(
        db,
        "request",
        "--group",
        "A",
        "--approval-ref",
        "APPROVAL-A-UNDECIDED",
        "--approved-by",
        "demo",
    )
    _check(
        checks,
        "A request rejected while no retain decision exists",
        req_a.get("ok") is False
        and req_a.get("preflight", {}).get("status") == "blocked_pending_decision"
        and req_a["preflight"]["acceptance_conflicts"][0]["business_refs"]
        == ["ACC-A-001", "ACC-A-OLD-002"],
        req_a,
    )

    req_b = _run(
        db,
        "request",
        "--group",
        "B",
        "--approval-ref",
        "APPROVAL-B-2026-001",
        "--approved-by",
        "王主管",
    )
    core.write_json(out / "04-request-b.json", req_b)
    artifacts["request_b"] = str(out / "04-request-b.json")
    _check(checks, "B approval accepted", req_b.get("ok") is True, req_b.get("request"))

    ready = workdir / "b.ready"
    cont = workdir / "b.continue"
    if ready.exists():
        ready.unlink()
    if cont.exists():
        cont.unlink()

    proc = subprocess.Popen(
        [
            sys.executable, "-m", "device_merge", "apply",
            "--db", str(db),
            "--request-id", req_b["request"]["request_id"],
            "--ready-file", str(ready),
            "--continue-file", str(cont),
            "--pause-timeout", "30",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    while not ready.exists():
        if proc.poll() is not None:
            break
        time.sleep(0.05)

    mid_live = _run(db, "live")
    core.write_json(out / "05-live-transient-reader.json", mid_live)
    artifacts["transient_live"] = str(out / "05-live-transient-reader.json")
    _check(
        checks,
        "transient reader sees complete old B relations while writes are uncommitted",
        _ref_state(mid_live, "B") == old_b,
        {"before": old_b, "transient": _ref_state(mid_live, "B")},
    )
    cont.write_text("go\n", encoding="utf-8")
    stdout, stderr = proc.communicate(timeout=60)
    applied_b = json.loads(stdout) if stdout.strip() else {"ok": False, "stderr": stderr}
    core.write_json(out / "06-apply-b.json", applied_b)
    artifacts["apply_b"] = str(out / "06-apply-b.json")
    _check(checks, "B apply commits", applied_b.get("ok") is True, applied_b)

    after_b = _run(db, "live")
    core.write_json(out / "07-live-after-b.json", after_b)
    artifacts["after_b_live"] = str(out / "07-live-after-b.json")
    state_b = _ref_state(after_b, "B")
    _check(
        checks,
        "B all real references moved to canonical 3",
        all(item["device_id"] == 3 for item in state_b["references"])
        and len(state_b["references"]) == 7,
        state_b,
    )
    _check(
        checks,
        "B retired device is merged into canonical",
        any(d["id"] == 4 and d["status"] == "merged" for d in state_b["devices"]),
        state_b["devices"],
    )
    _check(
        checks,
        "A untouched after B apply",
        _ref_state(after_b, "A") == old_a,
        {"before": old_a, "after": _ref_state(after_b, "A")},
    )

    old_b_hist = _run(db, "history", "--as-of", OLD, "--group", "B")
    core.write_json(out / "08-history-b-old.json", old_b_hist)
    artifacts["history_b_old"] = str(out / "08-history-b-old.json")
    old_refs = {
        f"{entry['ref_type']}:{entry['business_ref']}": entry["versions"][0]["device_no"]
        for entry in old_b_hist["groups"][0]["references"]
    }
    _check(
        checks,
        "old report still finds original numbers for B refs",
        old_refs.get("maintenance:WO-B-OLD-88") == "B-2001-old"
        and old_refs.get("inspection:INSP-B-OLD-99") == "B-2001-old",
        old_refs,
    )

    new_b_hist = _run(db, "history", "--as-of", NEW, "--group", "B")
    core.write_json(out / "09-history-b-new.json", new_b_hist)
    artifacts["history_b_new"] = str(out / "09-history-b-new.json")
    new_refs = {
        f"{entry['ref_type']}:{entry['business_ref']}": entry["versions"][-1]["device_no"]
        for entry in new_b_hist["groups"][0]["references"]
    }
    _check(
        checks,
        "report at new time finds canonical number for B refs",
        new_refs.get("maintenance:WO-B-OLD-88") == "B-2001",
        new_refs,
    )

    disconnect_db = out / "disconnect.sqlite"
    disc = _run(disconnect_db, "init", "--force")
    _check(checks, "disconnect fixture created", disc.get("ok"), disc.get("database"))
    req_d = _run(
        disconnect_db,
        "request",
        "--group",
        "B",
        "--approval-ref",
        "APPROVAL-B-DISCONNECT",
        "--approved-by",
        "王主管",
    )
    killed = subprocess.run(
        [
            sys.executable, "-m", "device_merge", "apply",
            "--db", str(disconnect_db),
            "--request-id", req_d["request"]["request_id"],
            "--disconnect-before-commit",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    disc_live = _run(disconnect_db, "live")
    core.write_json(out / "10-live-after-disconnect.json", disc_live)
    artifacts["disconnect_live"] = str(out / "10-live-after-disconnect.json")
    _check(
        checks,
        "disconnect after accepted request leaves complete old B state",
        killed.returncode != 0 and _ref_state(disc_live, "B") == old_b,
        {"exit": killed.returncode, "state": _ref_state(disc_live, "B")},
    )
    disc_hist = _run(disconnect_db, "history", "--as-of", OLD, "--group", "B")
    _check(
        checks,
        "old query works after failed apply",
        disc_hist.get("ok") is True
        and any(
            entry.get("business_ref") == "WO-B-OLD-88"
            for entry in disc_hist["groups"][0]["references"]
        ),
        disc_hist["groups"][0]["references"] if disc_hist.get("ok") else disc_hist,
    )
    _check(
        checks,
        "request remains accepted after disconnect",
        any(
            req["request_id"] == req_d["request"]["request_id"] and req["status"] == "accepted"
            for req in disc_live["requests"]
        ),
        disc_live["requests"],
    )
    retry = _run(
        disconnect_db,
        "request",
        "--group",
        "B",
        "--approval-ref",
        "APPROVAL-B-DISCONNECT",
        "--approved-by",
        "王主管",
        "--request-id",
        req_d["request"]["request_id"],
    )
    _check(
        checks,
        "retry with same request id is idempotent",
        retry.get("ok") is True and retry.get("created") is False,
        retry,
    )
    retried = subprocess.run(
        [
            sys.executable, "-m", "device_merge", "apply",
            "--db", str(disconnect_db),
            "--request-id", req_d["request"]["request_id"],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    retry_apply = json.loads(retried.stdout) if retried.stdout.strip() else {}
    _check(
        checks,
        "retry apply succeeds",
        retried.returncode == 0 and bool(retry_apply.get("ok")),
        retry_apply,
    )
    after_d = _run(disconnect_db, "live")
    _check(
        checks,
        "after successful retry new B state is complete",
        all(item["device_id"] == 3 for item in _ref_state(after_d, "B")["references"]),
        _ref_state(after_d, "B"),
    )
    after_d_hist = _run(disconnect_db, "history", "--as-of", NEW, "--group", "B")
    _check(
        checks,
        "history query reruns after recovery",
        after_d_hist.get("ok") is True
        and any(
            entry.get("business_ref") == "WO-B-OLD-88"
            and entry["versions"][-1]["device_no"] == "B-2001"
            for entry in after_d_hist["groups"][0]["references"]
        ),
        after_d_hist["groups"][0]["references"] if after_d_hist.get("ok") else after_d_hist,
    )

    preflight_a_approval = _run(
        db,
        "preflight",
        "--group",
        "A",
        "--retain-acceptance-ref",
        "ACC-A-001",
    )
    core.write_json(out / "11-preflight-a-retain.json", preflight_a_approval)
    artifacts["a_retain_preflight"] = str(out / "11-preflight-a-retain.json")
    _check(
        checks,
        "A becomes ready only with separate retain approval",
        preflight_a_approval.get("groups", [{}])[0].get("status") == "ready_with_retain"
        and by_code["A"]["status"] == "blocked_pending_decision",
        preflight_a_approval.get("groups", [{}])[0].get("findings"),
    )
    req_a2 = _run(
        db,
        "request",
        "--group",
        "A",
        "--approval-ref",
        "APPROVAL-A-RETAIN-2026-001",
        "--approved-by",
        "赵主管",
        "--retain-acceptance-ref",
        "ACC-A-001",
    )
    apply_a = _run(db, "apply", "--request-id", req_a2["request"]["request_id"])
    core.write_json(out / "12-apply-a-retain.json", apply_a)
    artifacts["apply_a"] = str(out / "12-apply-a-retain.json")
    state_a = _ref_state(_run(db, "live"), "A")
    kept = [ref for ref in state_a["references"] if ref["business_ref"] == "ACC-A-001"]
    dropped = [ref for ref in state_a["references"] if ref["business_ref"] == "ACC-A-OLD-002"]
    _check(
        checks,
        "A retain decision keeps one acceptance and preserves the other",
        apply_a.get("ok") is True
        and len(kept) == 1
        and kept[0]["status"] == "active"
        and len(dropped) == 1
        and dropped[0]["status"] == "superseded"
        and kept[0]["device_id"] == dropped[0]["device_id"] == 1,
        state_a["references"],
    )
    old_a_hist = _run(db, "history", "--as-of", OLD, "--group", "A")
    core.write_json(out / "13-history-a-old.json", old_a_hist)
    artifacts["history_a_old"] = str(out / "13-history-a-old.json")
    _check(
        checks,
        "old report finds both original A acceptance nos and refs",
        {
            entry["business_ref"]: entry["versions"][0]["device_no"]
            for entry in old_a_hist["groups"][0]["references"]
            if entry["ref_type"] == "acceptance"
        }
        == {"ACC-A-001": "A-1001", "ACC-A-OLD-002": "A-1001-old"},
        old_a_hist["groups"][0]["references"],
    )

    verified = _run(db, "verify")
    core.write_json(out / "14-verify.json", verified)
    artifacts["verify"] = str(out / "14-verify.json")
    _check(checks, "verify passes", verified.get("ok") is True, verified.get("checks"))

    rerun = _run(db, "history", "--as-of", OLD)
    core.write_json(out / "15-history-rerun.json", rerun)
    artifacts["history_rerun"] = str(out / "15-history-rerun.json")
    _check(
        checks,
        "historical query is stable when rerun",
        rerun == {**initial_hist, "exit_code": rerun.get("exit_code")},
        "compared full JSON body",
    )

    return {
        "ok": all(check["passed"] for check in checks),
        "database": str(db),
        "checks": checks,
        "artifacts": artifacts,
    }
