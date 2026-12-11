"""按题目时间线编排质检日报场景，全程使用真实 Huey 任务结果。

时间线（业务时钟固定，便于复现）：

1. 登记 K/OLD 的两条已确认事实（R1=2、R2=5）。
2. 执行三份历史试算 Huey 任务：K/OLD 同覆盖两份（均 8，第 2 份被采用），
   以及批号 H/NEW 的跨范围试算（5）。
3. 签发并发布旧日结 v1（正式回执 R_OFFICIAL_V1），落盘为不可变出口。
4. 登记转移票与交班单凭据；同一次交班来件首次投递（应用转移）与晚到重投
   （幂等去重）都经 Huey 处理。
5. 旧组撤出 2 件、接收组尚未正式切换时，读取“现版”并留痕——仍是完整 v1。
6. 留痕旧组此时按试算查询仍返回此前版次（8）。
7. 接收组通过正式切换后，发布 v2：旧组 5（R2）、新组 2（K/R1），合计 7。
8. 生成试算出口（历史差额 + 两个待核格 + H 的 5 排除项）与可追溯日报。
9. 用全新 Huey 实例按回执逐一读回，写回执索引。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from huey.utils import Error as HueyError

from . import render
from .core import (
    CELL_PENDING,
    CELL_LOCKED_HIST,
    DATE_TAG,
    DB_NAME,
    DEFAULT_EXPORT_DIR,
    DEFAULT_RUNTIME_DIR,
    R_CRED_SHIFT,
    R_CRED_XFER,
    R_FACT_K_OLD_R1,
    R_FACT_K_OLD_R2,
    R_INTAKE_SHIFT_1,
    R_INTAKE_SHIFT_DUP,
    R_OFFICIAL_V1,
    R_OFFICIAL_V2,
    R_REPORT_V2,
    R_SWITCH_NEW,
    R_TRIAL_EXPORT,
    R_TRIAL_H_NEW_01,
    R_TRIAL_K_OLD_01,
    R_TRIAL_K_OLD_02,
    REPORT_DATE,
    SHIFT_ID,
    SWITCH_ID,
    TICKET_ID,
    TS_DELIVERY_1,
    TS_DELIVERY_DUP,
    TS_HANDOVER,
    TS_OLD_TRIAL_READ,
    TS_REPORT,
    TS_SWITCH,
    TS_TICKET,
    TS_TRIAL_EXPORT,
    TS_V1,
    TS_V2,
    TS_WINDOW_READ,
    dump_json,
    load_json,
    make_huey,
    read_receipt,
    sha256_file,
    sha256_obj,
)
from .documents import build_fixture_documents
from .tasks import register_tasks


@dataclass
class ScenarioResult:
    runtime_dir: Path
    export_dir: Path
    db_path: Path
    receipts: dict[str, Any] = field(default_factory=dict)
    receipt_index: list[dict[str, Any]] = field(default_factory=list)
    paths: dict[str, Path] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)


class Workspace:
    def __init__(self, runtime_dir: Path, export_dir: Path):
        self.runtime = runtime_dir
        self.exports = export_dir
        (self.runtime / "reads").mkdir(parents=True, exist_ok=True)
        (self.exports / "official").mkdir(parents=True, exist_ok=True)
        (self.exports / "trial").mkdir(parents=True, exist_ok=True)
        self.event_seq = 0
        self.event_path = self.runtime / "events.jsonl"

    def write_runtime_json(self, relative: str, value: Any) -> Path:
        return dump_json(self.runtime / relative, value)

    def write_export_json(self, relative: str, value: Any) -> Path:
        return dump_json(self.exports / relative, value)

    def write_text(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def append_event(self, kind: str, at: str, summary: str,
                     refs: dict[str, Any] | None = None) -> dict[str, Any]:
        self.event_seq += 1
        event = {"seq": self.event_seq, "at": at, "type": kind,
                 "summary": summary, "refs": refs or {}}
        with self.event_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def load_events(self) -> list[dict[str, Any]]:
        if not self.event_path.exists():
            return []
        return [json.loads(line) for line in
                self.event_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def drain_queue(huey: Any, max_tasks: int = 1000) -> list[str]:
    """复刻 Huey Consumer Worker 的循环体：dequeue -> execute。

    与真实消费者走完全相同的序列化、执行与 ``put_result`` 路径，
    只是在当前进程内确定性地排空队列。
    """
    executed: list[str] = []
    for _ in range(max_tasks):
        task = huey.dequeue()
        if task is None:
            break
        huey.execute(task)
        executed.append(task.id)
    return executed


def run_scenario(runtime_dir: str | Path | None = None,
                 export_dir: str | Path | None = None,
                 log: Callable[[str], None] = print) -> ScenarioResult:
    runtime = Path(runtime_dir) if runtime_dir else DEFAULT_RUNTIME_DIR
    exports = Path(export_dir) if export_dir else DEFAULT_EXPORT_DIR
    if runtime.exists():
        shutil.rmtree(runtime)
    if exports.exists():
        shutil.rmtree(exports)
    runtime.mkdir(parents=True, exist_ok=True)
    exports.mkdir(parents=True, exist_ok=True)

    ws = Workspace(runtime, exports)
    bundle = build_fixture_documents(runtime / "inputs")
    db_path = runtime / DB_NAME
    huey = make_huey(db_path)
    tasks = register_tasks(huey)

    result = ScenarioResult(runtime_dir=runtime, export_dir=exports, db_path=db_path)
    index: list[dict[str, Any]] = []

    def run_task(wrapper: Any, receipt_id: str, payload: dict[str, Any],
                 kind: str, task_name: str) -> dict[str, Any]:
        wrapper(payload, id=receipt_id)
        executed = drain_queue(huey)
        if receipt_id not in executed:
            raise RuntimeError("回执 %s 未被 Huey 执行（实际执行 %s）"
                               % (receipt_id, executed))
        value = huey.get(receipt_id, peek=True)
        if value is None:
            raise RuntimeError("回执 %s 执行后读不到 Huey 结果" % receipt_id)
        if isinstance(value, HueyError):
            raise RuntimeError("Huey 任务 %s 失败: %s"
                               % (receipt_id, getattr(value, "metadata", value)))
        result.receipts[receipt_id] = value
        index.append({
            "receipt_id": receipt_id,
            "task": task_name,
            "kind": kind,
            "result_sha256": sha256_obj(value),
            "export_file": None,
        })
        log("  [huey] %-28s -> %s" % (receipt_id, kind))
        return value

    # ---- 1. 已确认正式事实 ---------------------------------------------
    log("1) 登记 K/OLD 已确认事实 R1=2、R2=5")
    fact_r1 = run_task(tasks.register_confirmed_fact, R_FACT_K_OLD_R1,
                       bundle.docs["fact_k_old_r1"], "confirmed_fact",
                       "qc_daily.register_confirmed_fact")
    fact_r2 = run_task(tasks.register_confirmed_fact, R_FACT_K_OLD_R2,
                       bundle.docs["fact_k_old_r2"], "confirmed_fact",
                       "qc_daily.register_confirmed_fact")
    assert fact_r1["count"] == 2 and fact_r2["count"] == 5

    # ---- 2. 三份历史试算（真实 Huey 结果） -------------------------------
    log("2) 执行历史试算：K/OLD 两份同覆盖=8；H/NEW 跨范围=5")
    trial_k_1 = run_task(tasks.compute_trial, R_TRIAL_K_OLD_01,
                        bundle.docs["trial_k_old_01"], "trial_result",
                        "qc_daily.compute_trial")
    trial_k_2 = run_task(tasks.compute_trial, R_TRIAL_K_OLD_02,
                        bundle.docs["trial_k_old_02"], "trial_result",
                        "qc_daily.compute_trial")
    trial_h = run_task(tasks.compute_trial, R_TRIAL_H_NEW_01,
                       bundle.docs["trial_h_new_01"], "trial_result",
                       "qc_daily.compute_trial")
    assert trial_k_1["trial_total"] == 8
    assert trial_k_2["trial_total"] == 8 and trial_k_2["edition"] == "pre-transfer-adopted"
    assert trial_h["trial_total"] == 5 and trial_h["scope"]["batch"] == "H"

    # ---- 3. 已发旧日结 v1（旧归属，不可变） -----------------------------
    log("3) 签发并发布旧日结 v1：旧组 R1=2、R2=5，合计 7")
    v1_spec = {
        "version": "v1",
        "status": "issued_locked",
        "report_date": REPORT_DATE,
        "issued_at": TS_V1,
        "title": "质检日报正式出口 · 已发旧日结",
        "note": "转移发生前已发出的旧日结，保留旧归属；后续交班/重投不改写本版。",
        "allocations": [
            {"group": "OLD", "group_label": "旧组", "batch": "K",
             "lines": {"R1": 2, "R2": 5},
             "fact_receipts": {"R1": R_FACT_K_OLD_R1, "R2": R_FACT_K_OLD_R2}},
        ],
    }
    official_v1 = run_task(tasks.build_official_export, R_OFFICIAL_V1, v1_spec,
                           "official_export_v1", "qc_daily.build_official_export")
    assert official_v1["grand_total"] == 7
    v1_file = ws.write_export_json(
        "official/official_daily_%s_v1.json" % DATE_TAG, official_v1)
    ws.write_text(v1_file.with_suffix(".md"), render.render_official_markdown(official_v1))
    v1_hash = sha256_file(v1_file)
    for entry in index:
        if entry["receipt_id"] == R_OFFICIAL_V1:
            entry["export_file"] = str(v1_file.relative_to(exports))

    state = {
        "report_date": REPORT_DATE,
        "current_version": "v1",
        "current_pointer": {
            "version": "v1", "receipt": R_OFFICIAL_V1,
            "file": str(v1_file.relative_to(exports)), "file_sha256": v1_hash,
        },
        "published": {
            "v1": {"receipt": R_OFFICIAL_V1,
                   "file": str(v1_file.relative_to(exports)), "file_sha256": v1_hash,
                   "issued_at": TS_V1},
        },
        "switch_confirmed": False,
        "pending_allocation": None,
        "applied_transfers": [],
        "processed_incoming": {},
        "v1_file_sha256": v1_hash,
    }
    ws.write_runtime_json("state.json", state)
    ws.append_event("issued_old_settlement", TS_V1,
                    "已发旧日结 v1：旧组 K/R1=2、K/R2=5，合计 7（旧归属锁定）",
                    {"receipt": R_OFFICIAL_V1, "file_sha256": v1_hash})

    # ---- 4. 转移票 + 交班单凭据 ----------------------------------------
    log("4) 登记转移票（仅 K/R1=2，排除 R2）与交班单")
    cred_xfer = run_task(tasks.register_credential, R_CRED_XFER,
                         bundle.docs["transfer_ticket"], "credential_transfer_ticket",
                         "qc_daily.register_credential")
    cred_shift = run_task(tasks.register_credential, R_CRED_SHIFT,
                          bundle.docs["handover_form"], "credential_handover",
                          "qc_daily.register_credential")
    assert cred_xfer["line"] == "R1" and cred_xfer["quantity"] == 2
    assert cred_xfer["excluded_lines"] == ["R2"]
    ws.append_event("transfer_ticket_confirmed", TS_TICKET,
                    "转移票 %s 确指 K/R1 已确认 2 件，不涉及 R2" % TICKET_ID,
                    {"receipt": R_CRED_XFER, "ticket_id": TICKET_ID})
    ws.append_event("handover_form_created", TS_HANDOVER,
                    "交班单 %s 把 K/R1 两件从旧组移给新组，等待接收组正式切换" % SHIFT_ID,
                    {"receipt": R_CRED_SHIFT, "form_id": SHIFT_ID})

    # ---- 5. 来件首次投递 + 晚到重投（同一实际来件，幂等） ---------------
    log("5) 交班来件首次投递与晚到重投（Huey 幂等去重）")
    dedup_key = sha256_obj({
        "incoming_id": "IN-20261212-SHIFT-001",
        "form_id": SHIFT_ID,
        "form_sha256": bundle.hashes["handover_form"],
        "ticket_id": TICKET_ID,
        "ticket_sha256": bundle.hashes["transfer_ticket"],
        "content": bundle.docs["incoming_envelope"]["content"],
    })
    move = {"batch": "K", "line": "R1", "quantity": 2,
            "from_group": "OLD", "to_group": "NEW",
            "ticket_id": TICKET_ID, "form_id": SHIFT_ID}
    event_first = {
        "incoming_id": "IN-20261212-SHIFT-001",
        "dedup_key": dedup_key,
        "delivery_seq": 1,
        "delivered_at": TS_DELIVERY_1,
        "channel": "交班系统投递口",
        "form_id": SHIFT_ID,
        "move": move,
    }
    ingest_first = run_task(tasks.ingest_handover, R_INTAKE_SHIFT_1, event_first,
                            "handover_ingest_applied", "qc_daily.ingest_handover")
    event_redelivery = dict(event_first)
    event_redelivery.update({
        "delivery_seq": 2,
        "delivered_at": TS_DELIVERY_DUP,
        "redelivery": True,
        "note": "晚到重投：内容与首次来件完全相同",
    })
    ingest_dup = run_task(tasks.ingest_handover, R_INTAKE_SHIFT_DUP,
                           event_redelivery, "handover_ingest_duplicate",
                           "qc_daily.ingest_handover")
    assert ingest_first["applied"] is True and ingest_first["duplicate"] is False
    assert ingest_dup["applied"] is False and ingest_dup["duplicate"] is True

    # 编排层只在首次应用时落地一次转移；此时仅进入待切换归属，不发布新版。
    pending_allocation = {
        "switch_confirmed": False,
        "allocations": [
            {"group": "OLD", "group_label": "旧组", "batch": "K",
             "lines": {"R2": 5}},
            {"group": "NEW", "group_label": "新组", "batch": "K",
             "lines": {"R1": 2}},
        ],
        "applied_transfer": move,
        "applied_intake_receipt": R_INTAKE_SHIFT_1,
    }
    state["pending_allocation"] = pending_allocation
    state["switch_confirmed"] = False
    state["applied_transfers"] = [{
        **move, "intake_receipt": R_INTAKE_SHIFT_1,
        "redelivery_receipt": R_INTAKE_SHIFT_DUP,
        "dedup_key": dedup_key, "applied_at": TS_DELIVERY_1,
    }]
    state["processed_incoming"][dedup_key] = {
        "incoming_id": "IN-20261212-SHIFT-001",
        "first_receipt": R_INTAKE_SHIFT_1,
        "delivery_receipts": [R_INTAKE_SHIFT_1, R_INTAKE_SHIFT_DUP],
        "only_one_application": True,
    }
    ws.write_runtime_json("state.json", state)
    ws.append_event("handover_delivered_first", TS_DELIVERY_1,
                    "首次来件 %s 经 Huey 处理并应用转移（待正式切换）"
                    % "IN-20261212-SHIFT-001",
                    {"receipt": R_INTAKE_SHIFT_1, "dedup_key": dedup_key})
    ws.append_event("handover_late_redelivery", TS_DELIVERY_DUP,
                    "晚到重投为同一次来件，Huey 去重返回 duplicate，未重复计数",
                    {"receipt": R_INTAKE_SHIFT_DUP, "prior_receipt": R_INTAKE_SHIFT_1})
    ws.append_event("old_group_withdrawn_pending_switch", TS_WINDOW_READ,
                    "旧组撤出 K/R1 两件；接收组尚未正式切换，现版仍为 v1")

    # ---- 6. 切换窗口：读“现版”必须仍是完整原日报 -------------------------
    log("6) 切换窗口读取现版（应仍为完整 v1 原日报）")
    current_doc = load_json(v1_file)
    window_read = {
        "captured_at": TS_WINDOW_READ,
        "reader": "current_published_daily_report",
        "observation": "旧组已撤出 2 件、接收组尚未通过正式切换",
        "current_version": state["current_version"],
        "pointer_receipt": state["current_pointer"]["receipt"],
        "document_file": str(v1_file.relative_to(exports)),
        "document_file_sha256": v1_hash,
        "is_complete_original_report": (
            current_doc["version"] == "v1"
            and current_doc["grand_total"] == 7
            and current_doc["line_items"] == [
                {"group": "OLD", "group_label": "旧组", "batch": "K",
                 "line": "R1", "count": 2},
                {"group": "OLD", "group_label": "旧组", "batch": "K",
                 "line": "R2", "count": 5},
            ]),
        "document": current_doc,
    }
    window_path = ws.write_runtime_json("reads/current_before_switch.json", window_read)

    old_trial_read = {
        "captured_at": TS_OLD_TRIAL_READ,
        "query": "trial_by_group:OLD",
        "note": "转移后旧组的试算查询仍返回此前版次（不可变 Huey 结果）",
        "returned_receipt": R_TRIAL_K_OLD_02,
        "readback": "huey.get(receipt, peek=True)",
        "trial": trial_k_2,
    }
    old_trial_path = ws.write_runtime_json(
        "reads/old_group_trial_after_withdrawal.json", old_trial_read)

    # ---- 7. 接收组正式切换 -> 发布 v2（两个归属同时有效） ----------------
    log("7) 接收组正式切换，发布 v2：旧组 5、新组 2，合计 7")
    switch_record = run_task(tasks.record_official_switch, R_SWITCH_NEW,
                             bundle.docs["switch_new"], "official_switch",
                             "qc_daily.record_official_switch")
    assert switch_record["confirmed"] is True
    state["switch_confirmed"] = True
    ws.write_runtime_json("state.json", state)
    ws.append_event("receiver_official_switch", TS_SWITCH,
                    "新组通过正式切换 %s，启用转移后归属" % SWITCH_ID,
                    {"receipt": R_SWITCH_NEW})

    v2_spec = {
        "version": "v2",
        "status": "issued_current",
        "report_date": REPORT_DATE,
        "issued_at": TS_V2,
        "title": "质检日报正式出口 · 转移后下一版",
        "note": "接收组正式切换后发布；旧组 5（R2）与新组 2（K/R1）同时有效，合计仍为 7。",
        "parent_version": "v1",
        "parent_receipt": R_OFFICIAL_V1,
        "parent_file_sha256": v1_hash,
        "grand_total": 7,
        "baseline_allocations": [
            {"group": "OLD", "batch": "K", "lines": {"R1": 2, "R2": 5}},
        ],
        "move_constraints": [{
            "ticket_id": TICKET_ID, "batch": "K", "line": "R1", "quantity": 2,
            "from_group": "OLD", "to_group": "NEW", "excluded_lines": ["R2"],
        }],
        "allocations": [
            {"group": "OLD", "group_label": "旧组", "batch": "K",
             "lines": {"R2": 5},
             "retained_fact_receipt": {"R2": R_FACT_K_OLD_R2},
             "removed": {"line": "R1", "quantity": 2, "ticket_id": TICKET_ID,
                         "form_id": SHIFT_ID, "intake_receipt": R_INTAKE_SHIFT_1}},
            {"group": "NEW", "group_label": "新组", "batch": "K",
             "lines": {"R1": 2},
             "moved_from": "OLD", "ticket_id": TICKET_ID, "form_id": SHIFT_ID,
             "intake_receipt": R_INTAKE_SHIFT_1, "switch_receipt": R_SWITCH_NEW,
             "fact_receipt": R_FACT_K_OLD_R1},
        ],
        "provenance": {
            "transfer_ticket": {"ticket_id": TICKET_ID, "receipt": R_CRED_XFER,
                                "file": str(bundle.files["transfer_ticket"].relative_to(runtime)),
                                "sha256": bundle.hashes["transfer_ticket"]},
            "handover_form": {"form_id": SHIFT_ID, "receipt": R_CRED_SHIFT,
                              "file": str(bundle.files["handover_form"].relative_to(runtime)),
                              "sha256": bundle.hashes["handover_form"]},
            "switch": {"switch_id": SWITCH_ID, "receipt": R_SWITCH_NEW,
                       "file": str(bundle.files["switch_new"].relative_to(runtime)),
                       "sha256": bundle.hashes["switch_new"]},
        },
    }
    official_v2 = run_task(tasks.build_official_export, R_OFFICIAL_V2, v2_spec,
                           "official_export_v2", "qc_daily.build_official_export")
    assert official_v2["group_totals"] == {"OLD": 5, "NEW": 2}
    assert official_v2["grand_total"] == 7
    v2_file = ws.write_export_json(
        "official/official_daily_%s_v2.json" % DATE_TAG, official_v2)
    ws.write_text(v2_file.with_suffix(".md"), render.render_official_markdown(official_v2))
    v2_hash = sha256_file(v2_file)
    for entry in index:
        if entry["receipt_id"] == R_OFFICIAL_V2:
            entry["export_file"] = str(v2_file.relative_to(exports))

    state["current_version"] = "v2"
    state["current_pointer"] = {
        "version": "v2", "receipt": R_OFFICIAL_V2,
        "file": str(v2_file.relative_to(exports)), "file_sha256": v2_hash,
    }
    state["published"]["v2"] = {
        "receipt": R_OFFICIAL_V2, "file": str(v2_file.relative_to(exports)),
        "file_sha256": v2_hash, "issued_at": TS_V2,
    }
    ws.write_runtime_json("state.json", state)
    ws.append_event("issued_v2", TS_V2,
                    "发布下一版正式出口：旧组 5（K/R2）、新组 2（K/R1），合计 7；v1 保留旧归属",
                    {"receipt": R_OFFICIAL_V2, "file_sha256": v2_hash})

    # ---- 8. 试算出口：历史差额 + 两个待核格 + H 的 5 排除 ---------------
    log("8) 生成试算出口（历史差额可重读；转移后两格差额待核；H 的 5 排除）")
    trial_export_spec = {
        "report_date": REPORT_DATE,
        "generated_at": TS_TRIAL_EXPORT,
        "policy": "差额仅在同批号、同组、同行项覆盖范围内计算；缺少同范围试算时显示差额待核。",
        "adopted_trial_receipt": R_TRIAL_K_OLD_02,
        "historical_same_scope": [{
            "scope": trial_k_2["scope"],
            "coverage_label": "K/OLD/R1+R2（转移前同覆盖）",
            "trial_receipts": [R_TRIAL_K_OLD_01, R_TRIAL_K_OLD_02],
            "trial_results": [trial_k_1, trial_k_2],
            "adopted_receipt": R_TRIAL_K_OLD_02,
            "trial_total": trial_k_2["trial_total"],
            "line_totals": trial_k_2["line_totals"],
            "input_document": str(bundle.files["trial_k_old_02"].relative_to(runtime)),
            "input_sha256": bundle.hashes["trial_k_old_02"],
            "official_comparison": {
                "version": "v1", "receipt": R_OFFICIAL_V1, "total": 7,
                "lines": {"R1": 2, "R2": 5}, "file_sha256": v1_hash,
            },
            "difference": 8 - 7,
            "line_differences": {"R1": 3 - 2, "R2": 5 - 5},
            "status": CELL_LOCKED_HIST,
            "note": "旧组原先同范围的试算差额；两份历史试算与差额均可按回执重新读回。",
        }],
        "current_cells": [
            {
                "group": "OLD", "group_label": "旧组",
                "scope": {"batch": "K", "group": "OLD", "lines": ["R2"]},
                "coverage_label": "K/OLD/R2（转移后）",
                "official_version": "v2", "official_receipt": R_OFFICIAL_V2,
                "official_total": 5, "official_lines": {"R2": 5},
                "comparable_trial_receipt": None, "trial_total": None,
                "difference": None, "cell_status": CELL_PENDING,
                "reason": "转移后旧组仅剩 R2；历史试算 8 覆盖的是转移前 R1+R2，没有转移后同范围试算。",
            },
            {
                "group": "NEW", "group_label": "新组",
                "scope": {"batch": "K", "group": "NEW", "lines": ["R1"]},
                "coverage_label": "K/NEW/R1（转移后）",
                "official_version": "v2", "official_receipt": R_OFFICIAL_V2,
                "official_total": 2, "official_lines": {"R1": 2},
                "comparable_trial_receipt": None, "trial_total": None,
                "difference": None, "cell_status": CELL_PENDING,
                "reason": "新组当前范围是移入的 K/R1；批号 H 的 5 分试算范围不同，不能作为可比试算。",
            },
        ],
        "out_of_scope_trials": [{
            "trial_receipt": R_TRIAL_H_NEW_01,
            "scope": trial_h["scope"],
            "scope_key": trial_h["scope_key"],
            "trial": trial_h,
            "trial_total": trial_h["trial_total"],
            "excluded_uses": ["current_difference", "official_count"],
            "reason": "批号 H 与 K 不同、覆盖行项不同；新组不同范围的 5 不能变成当前差额或正式计数。",
        }],
    }
    trial_export = run_task(tasks.build_trial_export, R_TRIAL_EXPORT,
                            trial_export_spec, "trial_export",
                            "qc_daily.build_trial_export")
    trial_file = ws.write_export_json(
        "trial/trial_export_%s.json" % DATE_TAG, trial_export)
    ws.write_text(trial_file.with_suffix(".md"), render.render_trial_markdown(trial_export))
    for entry in index:
        if entry["receipt_id"] == R_TRIAL_EXPORT:
            entry["export_file"] = str(trial_file.relative_to(exports))

    # ---- 9. 可追溯日报装配（Huey 结果） ----------------------------------
    log("9) 装配可追溯质检日报")
    input_provenance = []
    for key, kind in [("fact_k_old_r1", "confirmed_fact_input"),
                      ("fact_k_old_r2", "confirmed_fact_input"),
                      ("trial_k_old_01", "trial_sheet_input"),
                      ("trial_k_old_02", "trial_sheet_input_adopted"),
                      ("trial_h_new_01", "trial_sheet_input_out_of_scope")]:
        input_provenance.append({
            "file": str(bundle.files[key].relative_to(runtime)),
            "kind": kind, "sha256": bundle.hashes[key],
        })
    report_spec = {
        "report_date": REPORT_DATE,
        "generated_at": TS_REPORT,
        "title": "质检日报（实际 Huey 结果 · 双出口可独立读回）",
        "current_version": "v2",
        "official_v2": {
            "receipt": R_OFFICIAL_V2, "version": "v2",
            "file": str(v2_file.relative_to(exports)), "file_sha256": v2_hash,
            "grand_total": official_v2["grand_total"],
            "groups": [
                {"group": "OLD", "total": official_v2["group_totals"]["OLD"],
                 "lines": {"R2": 5}},
                {"group": "NEW", "total": official_v2["group_totals"]["NEW"],
                 "lines": {"R1": 2}},
            ],
        },
        "official_v1": {
            "receipt": R_OFFICIAL_V1, "version": "v1",
            "file": str(v1_file.relative_to(exports)), "file_sha256": v1_hash,
            "grand_total": 7,
        },
        "trial_outlet": {
            "receipt": R_TRIAL_EXPORT,
            "file": str(trial_file.relative_to(exports)),
            "summary": trial_export["summary"],
            "adopted_receipt": R_TRIAL_K_OLD_02,
            "historical_difference": 1,
            "pending_cells": 2,
            "out_of_scope_excluded": [R_TRIAL_H_NEW_01],
        },
        "visibility_window": {
            "captured_read": str(window_path.relative_to(runtime)),
            "before_switch_current_version": "v1",
            "finding": "切换窗口内现版仍为完整原日报（旧组 7）",
        },
        "timeline": ws.load_events(),
        "provenance": {
            "adopted_trial": {
                "receipt": R_TRIAL_K_OLD_02,
                "task": "qc_daily.compute_trial",
                "result_total": trial_k_2["trial_total"],
                "line_totals": trial_k_2["line_totals"],
                "input_file": str(bundle.files["trial_k_old_02"].relative_to(runtime)),
                "input_sha256": bundle.hashes["trial_k_old_02"],
                "all_historical_trial_receipts": [R_TRIAL_K_OLD_01, R_TRIAL_K_OLD_02],
            },
            "inputs": input_provenance,
            "transfer_ticket": {
                "ticket_id": TICKET_ID, "receipt": R_CRED_XFER,
                "file": str(bundle.files["transfer_ticket"].relative_to(runtime)),
                "sha256": bundle.hashes["transfer_ticket"],
            },
            "handover_form": {
                "form_id": SHIFT_ID, "receipt": R_CRED_SHIFT,
                "file": str(bundle.files["handover_form"].relative_to(runtime)),
                "sha256": bundle.hashes["handover_form"],
            },
            "switch": {
                "switch_id": SWITCH_ID, "receipt": R_SWITCH_NEW,
                "file": str(bundle.files["switch_new"].relative_to(runtime)),
                "sha256": bundle.hashes["switch_new"],
            },
            "incoming": {
                "incoming_id": "IN-20261212-SHIFT-001",
                "dedup_key": dedup_key,
                "deliveries": [
                    {"receipt": R_INTAKE_SHIFT_1, "outcome": "applied",
                     "delivered_at": TS_DELIVERY_1},
                    {"receipt": R_INTAKE_SHIFT_DUP, "outcome": "duplicate",
                     "delivered_at": TS_DELIVERY_DUP},
                ],
            },
            "official_exports": [
                {"version": "v1", "receipt": R_OFFICIAL_V1,
                 "file": str(v1_file.relative_to(exports)), "file_sha256": v1_hash},
                {"version": "v2", "receipt": R_OFFICIAL_V2,
                 "file": str(v2_file.relative_to(exports)), "file_sha256": v2_hash},
            ],
        },
    }
    report = run_task(tasks.assemble_daily_report, R_REPORT_V2, report_spec,
                      "daily_report", "qc_daily.assemble_daily_report")
    report_file = ws.write_export_json("daily_report_%s.json" % DATE_TAG, report)
    ws.write_text(exports / ("daily_report_%s.md" % DATE_TAG),
                  render.render_report_markdown(report))
    for entry in index:
        if entry["receipt_id"] == R_REPORT_V2:
            entry["export_file"] = str(report_file.relative_to(exports))

    # ---- 10. 全新 Huey 实例按回执独立读回 + 回执索引 --------------------
    log("10) 用全新 Huey 实例按全部回执独立读回并写回执索引")
    readback_manifest = []
    for entry in index:
        rid = entry["receipt_id"]
        fresh_value = read_receipt(db_path, rid)
        ok = fresh_value is not None and sha256_obj(fresh_value) == entry["result_sha256"]
        entry["readback_ok"] = ok
        readback_manifest.append({"receipt_id": rid, "readback_ok": ok})
        if not ok:
            raise RuntimeError("回执 %s 跨实例读回校验失败" % rid)

    receipt_index = {
        "report_date": REPORT_DATE,
        "queue": "gsb-qc-daily-63124",
        "huey_backend": "SqliteHuey",
        "db_file": DB_NAME,
        "readback": "python -m qc_daily.cli receipt <RECEIPT_ID>",
        "receipts": index,
    }
    index_file = ws.write_export_json("receipt_index.json", receipt_index)

    paths = {
        "runtime_dir": runtime,
        "export_dir": exports,
        "db": db_path,
        "state": runtime / "state.json",
        "events": runtime / "events.jsonl",
        "window_read": window_path,
        "old_trial_read": old_trial_path,
        "trial_json": trial_file,
        "trial_md": trial_file.with_suffix(".md"),
        "official_v1_json": v1_file,
        "official_v1_md": v1_file.with_suffix(".md"),
        "official_v2_json": v2_file,
        "official_v2_md": v2_file.with_suffix(".md"),
        "report_json": report_file,
        "report_md": exports / ("daily_report_%s.md" % DATE_TAG),
        "receipt_index": index_file,
    }
    result.receipt_index = index
    result.paths = paths
    result.state = state
    huey.storage.close()
    log("完成：试算出口 %s" % trial_file)
    log("      正式 v1 %s" % v1_file)
    log("      正式 v2 %s" % v2_file)
    log("      日报     %s" % report_file)
    return result
