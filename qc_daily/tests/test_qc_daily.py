"""GSB1109-PERSONAL-63124 质检日报场景的端到端验收测试。

覆盖题目全部硬性要求：

* 试算与正式两个出口都由真实 Huey 任务产出，且能按回执独立读回；
* 批号 K 旧组正式 R1=2/R2=5、同覆盖试算 8、历史差额 +1 与两份历史试算可重读；
* 批号 H 的新组 5 是跨范围试算，不得进入当前差额或正式计数；
* 转移票只指 K/R1；交班单移动 2 件；晚到重投幂等；
* 切换窗口内现版仍是完整 v1 原日报；v2 两个归属同时有效（旧 5 新 2，合计 7）；
* v1 旧日结文件哈希不变；报告追溯采用试算、输入与交班凭据；
* 真实 Huey Worker 线程循环能执行任务；CLI 可跨进程按回执查回。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from qc_daily.core import (
    DEFAULT_EXPORT_DIR,
    DEFAULT_RUNTIME_DIR,
    R_INTAKE_SHIFT_1,
    R_INTAKE_SHIFT_DUP,
    R_OFFICIAL_V1,
    R_OFFICIAL_V2,
    R_REPORT_V2,
    R_TRIAL_H_NEW_01,
    R_TRIAL_K_OLD_01,
    R_TRIAL_K_OLD_02,
    make_huey,
    read_receipt,
)
from qc_daily.scenario import run_scenario
from qc_daily.verify import evaluate_snapshot

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> types.SimpleNamespace:
    tmp = tmp_path_factory.mktemp("qc_daily")
    runtime = tmp / "runtime"
    exports = tmp / "exports"
    result = run_scenario(runtime, exports, log=lambda *_args: None)
    checks = evaluate_snapshot(runtime, exports)
    return types.SimpleNamespace(result=result, checks=checks,
                                 runtime=runtime, exports=exports, tmp=tmp)


def test_all_25_acceptance_checks_pass(world: types.SimpleNamespace) -> None:
    failed = [c for c in world.checks if not c.ok]
    assert not failed, "\n".join("%s: %s" % (c.name, c.detail) for c in failed)
    assert len(world.checks) >= 25


def test_key_numbers_are_real_huey_results_reread_by_receipt(
        world: types.SimpleNamespace) -> None:
    db = world.runtime / "quality_huey.db"

    trial_1 = read_receipt(db, R_TRIAL_K_OLD_01)
    trial_2 = read_receipt(db, R_TRIAL_K_OLD_02)
    trial_h = read_receipt(db, R_TRIAL_H_NEW_01)
    official_v1 = read_receipt(db, R_OFFICIAL_V1)
    official_v2 = read_receipt(db, R_OFFICIAL_V2)
    ingest_first = read_receipt(db, R_INTAKE_SHIFT_1)
    ingest_dup = read_receipt(db, R_INTAKE_SHIFT_DUP)

    assert trial_1["trial_total"] == 8
    assert trial_2["trial_total"] == 8
    assert trial_2["scope"] == {"batch": "K", "group": "OLD",
                               "lines": ["R1", "R2"]}
    assert trial_h["trial_total"] == 5 and trial_h["scope"]["batch"] == "H"

    assert official_v1["grand_total"] == 7
    assert {(i["line"]): i["count"] for i in official_v1["line_items"]} == {
        "R1": 2, "R2": 5}

    assert official_v2["grand_total"] == 7
    assert official_v2["group_totals"] == {"OLD": 5, "NEW": 2}
    assert {(i["group"], i["line"]): i["count"] for i in official_v2["line_items"]} == {
        ("OLD", "R2"): 5, ("NEW", "R1"): 2}

    assert ingest_first["applied"] is True and ingest_first["duplicate"] is False
    assert ingest_dup["applied"] is False and ingest_dup["duplicate"] is True
    assert ingest_first["dedup_key"] == ingest_dup["dedup_key"]


def test_cli_receipt_readback_in_fresh_process(world: types.SimpleNamespace) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "qc_daily.cli", "receipt", R_TRIAL_K_OLD_02,
         "--runtime", str(world.runtime)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    envelope = json.loads(proc.stdout)
    assert envelope["readable"] is True
    assert envelope["receipt"] == R_TRIAL_K_OLD_02
    assert envelope["result"]["trial_total"] == 8
    assert envelope["result"]["edition"] == "pre-transfer-adopted"

    proc_v2 = subprocess.run(
        [sys.executable, "-m", "qc_daily.cli", "receipt", R_OFFICIAL_V2,
         "--runtime", str(world.runtime)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert proc_v2.returncode == 0, proc_v2.stderr
    v2 = json.loads(proc_v2.stdout)["result"]
    assert v2["group_totals"] == {"OLD": 5, "NEW": 2}


def test_cli_verify_on_generated_workspace(world: types.SimpleNamespace) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "qc_daily.cli", "verify",
         "--runtime", str(world.runtime), "--exports", str(world.exports)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "25/25 项检查通过" in proc.stdout


def test_cli_export_commands(world: types.SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    from qc_daily.cli import main

    assert main(["trial", "--exports", str(world.exports)]) == 0
    trial_doc = json.loads(capsys.readouterr().out)
    assert trial_doc["outlet"] == "trial"
    assert trial_doc["summary"]["pending_cells"] == 2

    assert main(["trial", "--exports", str(world.exports), "--format", "md"]) == 0
    trial_md = capsys.readouterr().out
    assert "差额待核" in trial_md and R_TRIAL_K_OLD_02 in trial_md

    assert main(["official", "v1", "--exports", str(world.exports)]) == 0
    v1_doc = json.loads(capsys.readouterr().out)
    assert v1_doc["version"] == "v1" and v1_doc["grand_total"] == 7

    assert main(["official", "v2", "--exports", str(world.exports), "--format", "md"]) == 0
    v2_md = capsys.readouterr().out
    assert R_OFFICIAL_V2 in v2_md and "旧组（OLD）：仅保留 K/R2 = 5" in v2_md

    assert main(["report", "--exports", str(world.exports)]) == 0
    report_doc = json.loads(capsys.readouterr().out)
    assert report_doc["report_receipt"] == R_REPORT_V2


def test_window_read_captures_complete_original_v1(world: types.SimpleNamespace) -> None:
    window = json.loads((world.runtime / "reads" /
                         "current_before_switch.json").read_text(encoding="utf-8"))
    assert window["current_version"] == "v1"
    assert window["pointer_receipt"] == R_OFFICIAL_V1
    assert window["is_complete_original_report"] is True
    lines = {(i["group"], i["line"]): i["count"]
             for i in window["document"]["line_items"]}
    assert lines == {("OLD", "R1"): 2, ("OLD", "R2"): 5}

    state = json.loads((world.runtime / "state.json").read_text(encoding="utf-8"))
    assert state["current_version"] == "v2"
    assert state["switch_confirmed"] is True
    assert len(state["applied_transfers"]) == 1


def test_v1_file_bytes_unchanged_after_v2_publish(world: types.SimpleNamespace) -> None:
    state = json.loads((world.runtime / "state.json").read_text(encoding="utf-8"))
    v1_file = world.exports / state["published"]["v1"]["file"]
    assert v1_file.exists()
    import hashlib
    now_hash = hashlib.sha256(v1_file.read_bytes()).hexdigest()
    assert now_hash == state["v1_file_sha256"] == state["published"]["v1"]["file_sha256"]


def test_trial_export_pending_cells_and_h_exclusion(world: types.SimpleNamespace) -> None:
    trial = json.loads((world.exports / "trial" /
                        "trial_export_20261212.json").read_text(encoding="utf-8"))
    cells = trial["current_cells"]
    assert {(c["group"], tuple(c["scope"]["lines"])) for c in cells} == {
        ("OLD", ("R2",)), ("NEW", ("R1",))}
    for cell in cells:
        assert cell["cell_status"] == "difference_pending_verification"
        assert cell["difference"] is None and cell["trial_total"] is None
    h = trial["out_of_scope_trials"][0]
    assert h["trial_receipt"] == R_TRIAL_H_NEW_01 and h["trial_total"] == 5
    assert h["scope"]["batch"] == "H"
    assert set(h["excluded_uses"]) == {"current_difference", "official_count"}

    report = json.loads((world.exports / "daily_report_20261212.json").read_text(encoding="utf-8"))
    assert report["official_v2"]["groups"] == [
        {"group": "OLD", "total": 5, "lines": {"R2": 5}},
        {"group": "NEW", "total": 2, "lines": {"R1": 2}}]
    # 批号 H 的 5 不得成为新组的正式计数：新组当前只有移入的 K/R1=2。
    new_group = next(g for g in report["official_v2"]["groups"] if g["group"] == "NEW")
    assert new_group["total"] == 2 and new_group["lines"] == {"R1": 2}


def test_provenance_chain_complete(world: types.SimpleNamespace) -> None:
    report = json.loads((world.exports / "daily_report_20261212.json").read_text(encoding="utf-8"))
    prov = report["provenance"]
    assert prov["adopted_trial"]["receipt"] == R_TRIAL_K_OLD_02
    assert prov["adopted_trial"]["all_historical_trial_receipts"] == [
        R_TRIAL_K_OLD_01, R_TRIAL_K_OLD_02]
    adopted_input = world.runtime / prov["adopted_trial"]["input_file"]
    assert adopted_input.exists()
    assert prov["transfer_ticket"]["ticket_id"] == "XFER-K-R1-20261212-01"
    assert prov["handover_form"]["form_id"] == "SHIFT-20261212-01"
    assert prov["switch"]["switch_id"] == "SWITCH-NEW-20261212-01"
    assert [d["outcome"] for d in prov["incoming"]["deliveries"]] == [
        "applied", "duplicate"]
    assert {e["version"] for e in prov["official_exports"]} == {"v1", "v2"}


def test_real_huey_worker_thread_processes_tasks(tmp_path: Path) -> None:
    """用 Huey Consumer 的真实 Worker 线程循环（dequeue/execute/put_result）。"""
    from huey.consumer import Consumer
    from qc_daily.tasks import register_tasks

    db_path = tmp_path / "worker_quality_huey.db"
    huey = make_huey(db_path)
    tasks = register_tasks(huey)
    consumer = Consumer(huey, workers=1, periodic=False, check_worker_health=False,
                        initial_delay=0.01, backoff=1.1, max_delay=0.05)
    _worker_impl, worker_thread = consumer.worker_threads[0]
    worker_thread.start()
    try:
        rid_a = "QC-TEST-WORKER-TRIAL-A"
        rid_b = "QC-TEST-WORKER-TRIAL-B"
        sheet_a = {"sheet_id": "TIN-TEST-A", "edition": "worker-test",
                   "scope": {"batch": "K", "group": "OLD", "lines": ["R1"]},
                   "items": [{"line": "R1", "count": 2}]}
        sheet_b = {"sheet_id": "TIN-TEST-B", "edition": "worker-test",
                   "scope": {"batch": "K", "group": "OLD", "lines": ["R2"]},
                   "items": [{"line": "R2", "count": 5}]}
        tasks.compute_trial(sheet_a, id=rid_a)
        tasks.compute_trial(sheet_b, id=rid_b)

        deadline = time.monotonic() + 15
        values: dict[str, object] = {}
        while time.monotonic() < deadline and len(values) < 2:
            for rid in (rid_a, rid_b):
                if rid not in values:
                    value = huey.get(rid, peek=True)
                    if value is not None:
                        values[rid] = value
            time.sleep(0.02)
        assert values[rid_a]["trial_total"] == 2
        assert values[rid_b]["trial_total"] == 5
    finally:
        consumer.stop_flag.set()
        worker_thread.join(timeout=5)
        huey.storage.close()


def test_shipped_default_deliverables_pass_verify() -> None:
    """仓库内随方案生成的默认交付物（qc_daily/exports + runtime）也必须全绿。"""
    index = DEFAULT_EXPORT_DIR / "receipt_index.json"
    if not index.exists():
        pytest.skip("默认交付物尚未生成（先运行 python -m qc_daily.cli run）")
    checks = evaluate_snapshot(DEFAULT_RUNTIME_DIR, DEFAULT_EXPORT_DIR)
    failed = [c for c in checks if not c.ok]
    assert not failed, "\n".join("%s: %s" % (c.name, c.detail) for c in failed)
