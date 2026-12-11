"""对已落盘的交付物做独立校验：每条题目要求对应一个 Check。

``evaluate_snapshot`` 只依赖运行目录与出口目录中的文件 + Huey SQLite
结果库（用全新 Huey 实例按回执读回），因此 CLI ``verify`` 与 pytest
共用同一套验收逻辑。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .core import (
    CELL_PENDING,
    CELL_LOCKED_HIST,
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
    Check,
    load_json,
    read_receipt,
    sha256_file,
    sha256_obj,
)


def _read_events(runtime: Path) -> list[dict[str, Any]]:
    path = runtime / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def evaluate_snapshot(runtime_dir: str | Path | None = None,
                      export_dir: str | Path | None = None) -> list[Check]:
    runtime = Path(runtime_dir) if runtime_dir else DEFAULT_RUNTIME_DIR
    exports = Path(export_dir) if export_dir else DEFAULT_EXPORT_DIR
    checks: list[Check] = []

    def ck(name: str, ok: bool, detail: str = "") -> None:
        checks.append(Check(name, bool(ok), detail))

    # ---- 载入交付物 -----------------------------------------------------
    index_path = exports / "receipt_index.json"
    ck("receipt_index_exists", index_path.exists(), str(index_path))
    index = load_json(index_path) if index_path.exists() else {"receipts": []}
    entries = {e["receipt_id"]: e for e in index.get("receipts", [])}

    v1_path = exports / "official" / "official_daily_20261212_v1.json"
    v2_path = exports / "official" / "official_daily_20261212_v2.json"
    trial_path = exports / "trial" / "trial_export_20261212.json"
    report_path = exports / "daily_report_20261212.json"
    state_path = runtime / "state.json"
    window_path = runtime / "reads" / "current_before_switch.json"
    old_trial_read_path = runtime / "reads" / "old_group_trial_after_withdrawal.json"

    for label, path in [("official_v1_file", v1_path), ("official_v2_file", v2_path),
                       ("trial_export_file", trial_path), ("daily_report_file", report_path),
                       ("state_file", state_path), ("window_read_file", window_path),
                       ("old_trial_read_file", old_trial_read_path)]:
        ck("artifact_present:%s" % label, path.exists(), str(path))

    if not all(p.exists() for p in (v1_path, v2_path, trial_path, report_path,
                                    state_path, window_path, old_trial_read_path)):
        return checks

    v1 = load_json(v1_path)
    v2 = load_json(v2_path)
    trial = load_json(trial_path)
    report = load_json(report_path)
    state = load_json(state_path)
    window = load_json(window_path)
    old_trial_read = load_json(old_trial_read_path)
    events = _read_events(runtime)
    db_path = runtime / DB_NAME

    # ---- 1. 全部回执可按回执从真实 Huey 结果库独立读回 ------------------
    read_values: dict[str, Any] = {}
    readback_ok = True
    readback_detail = []
    for rid in entries:
        try:
            value = read_receipt(db_path, rid)
        except Exception as exc:  # noqa: BLE001
            value = None
            readback_detail.append("%s: %s" % (rid, exc))
        if value is None:
            readback_ok = False
            readback_detail.append("%s 读不到" % rid)
        else:
            read_values[rid] = value
            entry = entries[rid]
            if entry.get("result_sha256") and sha256_obj(value) != entry["result_sha256"]:
                readback_ok = False
                readback_detail.append("%s 结果哈希不一致" % rid)
    ck("all_receipts_readable_from_real_huey", readback_ok and len(entries) >= 12,
       "共 %d 张回执；%s" % (len(entries), "; ".join(readback_detail[:5]) or "全新 Huey 实例 peek 读回一致"))

    def rv(rid: str) -> Any:
        return read_values.get(rid)

    # ---- 2. 旧组 K 两份历史试算均可重读，采用版次=8 ---------------------
    t1 = rv(R_TRIAL_K_OLD_01)
    t2 = rv(R_TRIAL_K_OLD_02)
    ck("two_historical_k_old_trials_reread",
       isinstance(t1, dict) and isinstance(t2, dict)
       and t1.get("trial_total") == 8 and t2.get("trial_total") == 8
       and t1.get("receipt_kind") == "trial_result"
       and t2.get("scope", {}).get("batch") == "K"
       and t2.get("scope", {}).get("group") == "OLD"
       and set(t2.get("scope", {}).get("lines", [])) == {"R1", "R2"},
       "回执 %s=8(%s)，%s=8(%s)" % (R_TRIAL_K_OLD_01, t1 and t1.get("edition"),
                                     R_TRIAL_K_OLD_02, t2 and t2.get("edition")))
    ck("adopted_trial_is_second_edition",
       report["provenance"]["adopted_trial"]["receipt"] == R_TRIAL_K_OLD_02
       and trial["adopted_trial_receipt"] == R_TRIAL_K_OLD_02
       and report["provenance"]["adopted_trial"]["result_total"] == 8,
       "日报与试算出口均指向 %s" % R_TRIAL_K_OLD_02)

    # ---- 3. 历史同范围差额 +1 可重读 ------------------------------------
    hist = trial["historical_same_scope"][0]
    ck("historical_same_scope_difference_locked",
       hist["status"] == CELL_LOCKED_HIST
       and hist["trial_total"] == 8
       and hist["official_comparison"]["receipt"] == R_OFFICIAL_V1
       and hist["official_comparison"]["total"] == 7
       and hist["difference"] == 1
       and hist["line_differences"] == {"R1": 1, "R2": 0}
       and hist["trial_receipts"] == [R_TRIAL_K_OLD_01, R_TRIAL_K_OLD_02],
       "试算 8 - v1 同范围正式 7 = +1；分行 R1 +1 / R2 0")

    # ---- 4. 批号 H 的 5 是跨范围试算，被排除 -----------------------------
    th = rv(R_TRIAL_H_NEW_01)
    h_entry = trial["out_of_scope_trials"][0] if trial.get("out_of_scope_trials") else {}
    ck("batch_h_trial_5_is_out_of_scope",
       isinstance(th, dict) and th.get("trial_total") == 5
       and th.get("scope", {}).get("batch") == "H"
       and h_entry.get("trial_receipt") == R_TRIAL_H_NEW_01
       and h_entry.get("trial_total") == 5
       and h_entry.get("excluded_uses") == ["current_difference", "official_count"],
       "H/NEW 试算 5 仅作历史回执保留并标记排除")

    # ---- 5. v1 已发旧日结保留旧归属且文件未被改写 ------------------------
    v1_lines = {(i["group"], i["line"]): i["count"] for i in v1["line_items"]}
    v1_hash_now = sha256_file(v1_path)
    ck("v1_issued_old_settlement_keeps_old_attribution",
       v1["version"] == "v1" and v1["status"] == "issued_locked"
       and v1["grand_total"] == 7
       and v1_lines.get(("OLD", "R1")) == 2
       and v1_lines.get(("OLD", "R2")) == 5
       and rv(R_OFFICIAL_V1) is not None
       and v1_hash_now == state["v1_file_sha256"] == state["published"]["v1"]["file_sha256"],
       "v1 始终为 OLD/R1=2、OLD/R2=5、合计 7；文件 sha256 与签发时一致")

    # ---- 6. v2 新正式合计 7：旧组 5、新组 2，严格符合转移票 -------------
    v2_lines = {(i["group"], i["line"]): i["count"] for i in v2["line_items"]}
    ck("v2_new_official_totals_old5_new2",
       v2["version"] == "v2" and v2["grand_total"] == 7
       and v2["group_totals"] == {"OLD": 5, "NEW": 2}
       and v2_lines.get(("OLD", "R2")) == 5
       and ("OLD", "R1") not in v2_lines
       and v2_lines.get(("NEW", "R1")) == 2
       and ("NEW", "R2") not in v2_lines
       and rv(R_OFFICIAL_V2) is not None,
       "v2：OLD 仅 R2=5；NEW 仅 K/R1=2；总计 7")
    xfer = rv(R_CRED_XFER)
    ck("transfer_ticket_scope_exact_k_r1_only",
       isinstance(xfer, dict) and xfer.get("batch") == "K"
       and xfer.get("line") == "R1" and xfer.get("quantity") == 2
       and xfer.get("from_group") == "OLD" and xfer.get("to_group") == "NEW"
       and xfer.get("excluded_lines") == ["R2"]
       and v2["move_constraints"][0]["excluded_lines"] == ["R2"],
       "转移票 %s 确指 K/R1=2 且明确排除 R2" % xfer.get("credential_id"))

    # ---- 7. 晚到重投幂等：同一实际来件只应用一次 -------------------------
    i1 = rv(R_INTAKE_SHIFT_1)
    i2 = rv(R_INTAKE_SHIFT_DUP)
    processed = state.get("processed_incoming", {})
    only_one = len(state.get("applied_transfers", [])) == 1
    dedup_ok = (
        isinstance(i1, dict) and i1.get("applied") is True and i1.get("duplicate") is False
        and isinstance(i2, dict) and i2.get("applied") is False and i2.get("duplicate") is True
        and i1.get("dedup_key") == i2.get("dedup_key")
        and only_one
        and len(processed) == 1
        and next(iter(processed.values()))["only_one_application"] is True
        and set(next(iter(processed.values()))["delivery_receipts"])
        == {R_INTAKE_SHIFT_1, R_INTAKE_SHIFT_DUP}
    )
    ck("late_redelivery_counts_as_one_incoming_item", dedup_ok,
       "首次 %s=applied；重投 %s=duplicate；state 中应用转移恰好 1 条"
       % (R_INTAKE_SHIFT_1, R_INTAKE_SHIFT_DUP))

    # ---- 8. 切换窗口读到的现版仍是完整原日报 -----------------------------
    ck("window_current_read_still_complete_original_v1",
       window.get("current_version") == "v1"
       and window.get("pointer_receipt") == R_OFFICIAL_V1
       and window.get("is_complete_original_report") is True
       and window["document"]["grand_total"] == 7
       and {(i["line"]): i["count"] for i in window["document"]["line_items"]}
       == {"R1": 2, "R2": 5}
       and state["current_pointer"]["version"] == "v2",
       "14:25 窗口读取留痕指向 v1 完整原日报；最终指针已在切换后推进到 v2")

    # ---- 9. 旧组转移后试算查询仍返回此前版次 8 ---------------------------
    ck("old_group_trial_query_returns_prior_edition",
       old_trial_read.get("returned_receipt") == R_TRIAL_K_OLD_02
       and old_trial_read.get("trial", {}).get("trial_total") == 8
       and old_trial_read["trial"].get("edition") == "pre-transfer-adopted"
       and isinstance(rv(R_TRIAL_K_OLD_02), dict)
       and rv(R_TRIAL_K_OLD_02).get("trial_total") == 8,
       "转移后按旧组查试算，Huey 不可变结果仍是旧版次 8")

    # ---- 10. 当前两组差额格均为待核，且没有被 H 的 5 污染 ---------------
    cells = trial.get("current_cells", [])
    cell_ok = (len(cells) == 2
               and all(c["cell_status"] == CELL_PENDING
                       and c["difference"] is None
                       and c["trial_total"] is None
                       and c["comparable_trial_receipt"] is None
                       for c in cells)
               and {(c["group"], tuple(c["scope"]["lines"])) for c in cells}
               == {("OLD", ("R2",)), ("NEW", ("R1",))})
    ck("post_transfer_cells_show_difference_pending", cell_ok,
       "OLD/K/R2 与 NEW/K/R1 两格均无同范围试算，显示差额待核")
    trial_blob = json.dumps(trial, ensure_ascii=False)
    report_blob = json.dumps(report, ensure_ascii=False)
    h_pollution = (
        # H 的 5 只允许出现在 out_of_scope / provenance 排除语境中，
        # 当前差额单元格与 v2 正式计数中不得出现“新组=5”。
        all(c["official_total"] != 5 or c["scope"]["batch"] != "H" for c in cells)
        and v2["group_totals"]["NEW"] == 2
        and report["official_v2"]["groups"][1]["total"] == 2
        and '"trial_total": 5' in trial_blob  # 仅作为跨范围历史项存在
        and trial["current_cells"][1]["official_total"] == 2
    )
    ck("batch_h_5_never_becomes_current_difference_or_count", h_pollution,
       "H 的 5 仅存在于 out_of_scope_trials；当前格差额为空、新组正式=2")

    # ---- 11. 下一版两个归属同时有效 + 报告与出口回执齐备 -----------------
    ck("next_version_both_attributions_simultaneously_valid",
       state["current_version"] == "v2"
       and state["switch_confirmed"] is True
       and report["current_version"] == "v2"
       and report["report_receipt"] == R_REPORT_V2
       and rv(R_REPORT_V2) is not None
       and rv(R_TRIAL_EXPORT) is not None
       and trial["export_receipt"] == R_TRIAL_EXPORT
       and report["trial_outlet"]["receipt"] == R_TRIAL_EXPORT,
       "v2 单文档同时含 OLD=5 与 NEW=2；试算/日报出口均为真实 Huey 回执")

    # ---- 12. 追溯链：采用试算、输入、交班凭据、投递、版本 ----------------
    prov = report.get("provenance", {})
    adopted = prov.get("adopted_trial", {})
    inputs = {i["file"]: i for i in prov.get("inputs", [])}
    adopted_input_rel = adopted.get("input_file")
    adopted_input_path = runtime / adopted_input_rel if adopted_input_rel else None
    input_hash_ok = (
        adopted_input_path is not None and adopted_input_path.exists()
        and sha256_obj(load_json(adopted_input_path)) == adopted.get("input_sha256")
        and adopted.get("input_sha256") == inputs.get(adopted_input_rel, {}).get("sha256")
    )
    cred_ok = all([
        prov.get("transfer_ticket", {}).get("receipt") == R_CRED_XFER
        and rv(R_CRED_XFER) is not None
        and (runtime / prov["transfer_ticket"]["file"]).exists()
        and sha256_obj(load_json(runtime / prov["transfer_ticket"]["file"]))
        == prov["transfer_ticket"]["sha256"],
        prov.get("handover_form", {}).get("receipt") == R_CRED_SHIFT
        and rv(R_CRED_SHIFT) is not None
        and (runtime / prov["handover_form"]["file"]).exists()
        and sha256_obj(load_json(runtime / prov["handover_form"]["file"]))
        == prov["handover_form"]["sha256"],
        prov.get("switch", {}).get("receipt") == R_SWITCH_NEW
        and rv(R_SWITCH_NEW) is not None
        and (runtime / prov["switch"]["file"]).exists(),
    ])
    delivery_refs = {d["receipt"]: d["outcome"] for d in prov.get("incoming", {}).get("deliveries", [])}
    chain_ok = (
        input_hash_ok and cred_ok
        and delivery_refs == {R_INTAKE_SHIFT_1: "applied", R_INTAKE_SHIFT_DUP: "duplicate"}
        and {e["receipt"] for e in prov.get("official_exports", [])}
        == {R_OFFICIAL_V1, R_OFFICIAL_V2}
        and adopted.get("all_historical_trial_receipts") == [R_TRIAL_K_OLD_01, R_TRIAL_K_OLD_02]
        and len(events) >= 6
    )
    ck("report_traces_adopted_trial_inputs_and_handover_credentials", chain_ok,
       "日报追溯到采用试算 %s 及其输入哈希、转移票/交班单/切换回执与来件投递记录"
       % adopted.get("receipt"))

    # ---- 13. 两个出口可独立读回（JSON + Markdown 均存在且自洽） ----------
    md_files = [exports / "trial" / "trial_export_20261212.md",
                exports / "official" / "official_daily_20261212_v1.md",
                exports / "official" / "official_daily_20261212_v2.md",
                exports / "daily_report_20261212.md"]
    md_ok = all(p.exists() and p.stat().st_size > 200 for p in md_files)
    ck("two_outlets_independently_readable_files", md_ok
       and trial.get("outlet") == "trial" and v1.get("outlet") == "official"
       and v2.get("outlet") == "official" and report.get("outlet") == "daily_report",
       "试算出口与正式出口(v1/v2)均有独立 JSON+Markdown，可脱离应用直接读回")

    # ---- 14. 回执索引覆盖全部关键回执 ------------------------------------
    required = {R_FACT_K_OLD_R1, R_FACT_K_OLD_R2, R_TRIAL_K_OLD_01, R_TRIAL_K_OLD_02,
                R_TRIAL_H_NEW_01, R_CRED_XFER, R_CRED_SHIFT, R_INTAKE_SHIFT_1,
                R_INTAKE_SHIFT_DUP, R_SWITCH_NEW, R_OFFICIAL_V1, R_OFFICIAL_V2,
                R_TRIAL_EXPORT, R_REPORT_V2}
    missing = required - set(entries)
    ck("receipt_index_covers_every_receipt", not missing
       and all(e.get("readback_ok") for e in index.get("receipts", [])),
       "索引含 %d 张回执；缺失=%s" % (len(required), sorted(missing) or "无"))

    return checks


def all_passed(checks: list[Check]) -> bool:
    return all(check.ok for check in checks)
