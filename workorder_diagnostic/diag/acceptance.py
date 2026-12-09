"""验收断言：把题面的关键对照条件固化为可重复执行的检查。

``verify_probe.py`` 与 pytest 共用本模块，避免“测试与探针各算一套”。
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from . import core

R1 = "REL-20261202-NOON"
R2 = "REL-20261202-SUPP"
R3 = "REL-20261125-EVENING"
R4 = "REL-20261210-RECHECK-D01"
ORDER_A = "WO-20261201-007"
ORDER_B = "WO-20261201-014"


@dataclass
class Check:
    check_id: str
    name: str
    passed: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _one(conn, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return row


def _snap(conn, release_id: str, order_id: str) -> dict[str, Any]:
    row = _one(
        conn,
        "SELECT * FROM snap_order_state WHERE release_id=? AND order_id=?",
        (release_id, order_id),
    )
    return dict(row) if row else {}


def _ticket_ids(value: str) -> list[str]:
    return json.loads(value) if value else []


def run_readonly_checks(db_path: Path, shard_dir: Path | None = None) -> list[Check]:
    checks: list[Check] = []

    def add(check_id: str, name: str, ok: bool, detail: str) -> None:
        checks.append(Check(check_id, name, bool(ok), detail))

    conn = core.connect(Path(db_path))
    try:
        # C01 交付对象与视图齐备
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            ).fetchall()
        }
        required = {
            "releases", "tickets", "raw_receiving", "raw_status", "segments",
            "commitments", "snap_order_state", "snap_segment_state",
            "snap_ticket_usage", "snap_release_metrics", "release_manifest",
            "v_release_board", "v_ticket_provenance", "v_late_tickets",
            "v_excluded_intransit", "v_true_closed_duration", "v_key_cases",
            "v_legacy_current_panel", "v_panel_reconciliation", "v_release_summary",
            "v_panel_bridge",
        }
        missing = required - tables
        add("C01", "Datasette 诊断库表/视图齐备", not missing,
            f"缺失: {sorted(missing)}" if missing else f"{len(required)} 张表/视图均存在")

        # C02 双截止时点
        r1 = dict(_one(conn, "SELECT * FROM releases WHERE release_id=?", (R1,)))
        r2 = dict(_one(conn, "SELECT * FROM releases WHERE release_id=?", (R2,)))
        r3 = dict(_one(conn, "SELECT * FROM releases WHERE release_id=?", (R3,)))
        cut_ok = (
            r1["business_cutoff_at"] == "2026-12-02 12:00:00"
            and r1["evidence_cutoff_at"] == r1["business_cutoff_at"] == r1["signed_at"]
            and r2["business_cutoff_at"] == r1["business_cutoff_at"]
            and r2["evidence_cutoff_at"] > r2["business_cutoff_at"]
            and r2["supplement_of"] == R1
            and r3["business_cutoff_at"] == "2026-11-25 18:00:00"
        )
        add("C02", "每次发布具备业务/证据双截止，R2 与 R1 同一业务时点",
            cut_ok,
            f"R1 bc={r1['business_cutoff_at']} ec={r1['evidence_cutoff_at']}; "
            f"R2 bc={r2['business_cutoff_at']} ec={r2['evidence_cutoff_at']}; "
            f"R3 bc={r3['business_cutoff_at']}")

        # C03 旧版 R1：A 仍为 120 分钟已结，重开票未采用
        a1 = _snap(conn, R1, ORDER_A)
        a1_used = _ticket_ids(a1.get("used_ticket_ids", "[]"))
        c03 = (
            a1.get("state_class") == "TRUE_CLOSED"
            and a1.get("closed_segment_minutes") == 120
            and a1.get("open_segment_minutes") == 0
            and "TKT-A-ISSUE1" in a1_used
            and "TKT-A-RCV" in a1_used
            and "TKT-CMT-D01" in a1_used
            and "TKT-A-REOPEN" not in a1_used
        )
        add("C03", "旧版 R1：A 呈现周二 2 小时已结且未用重开票",
            c03,
            f"state={a1.get('state_class')} closed={a1.get('closed_segment_minutes')} "
            f"open={a1.get('open_segment_minutes')} used={a1_used}")

        # C04 补齐版 R2：同一业务时点 A 为 180 分钟在途，保留 120 分钟历史段
        a2 = _snap(conn, R2, ORDER_A)
        a2_used = _ticket_ids(a2.get("used_ticket_ids", "[]"))
        c04 = (
            a2.get("state_class") == "IN_TRANSIT"
            and a2.get("open_segment_minutes") == 180
            and a2.get("closed_segment_minutes") == 120
            and a2.get("true_closed_minutes") == 0
            and "TKT-A-REOPEN" in a2_used
            and "TKT-A-ISSUE1" in a2_used
        )
        add("C04", "补齐版 R2：同一业务时点 A 见 3 小时（180 分钟）在途",
            c04,
            f"state={a2.get('state_class')} open={a2.get('open_segment_minutes')} "
            f"closed_history={a2.get('closed_segment_minutes')} used={a2_used}")

        # C05 两版各自可查真实状态票；两张源表都能查到 A
        prov = {
            (r["release_id"], r["ticket_id"]): dict(r)
            for r in conn.execute(
                "SELECT * FROM v_ticket_provenance WHERE order_id=?", (ORDER_A,)
            ).fetchall()
        }
        r1_issue = prov.get((R1, "TKT-A-ISSUE1"))
        r2_reopen = prov.get((R2, "TKT-A-REOPEN"))
        recv_a = conn.execute(
            "SELECT COUNT(*) FROM raw_receiving WHERE order_id=?", (ORDER_A,)
        ).fetchone()[0]
        status_a = conn.execute(
            "SELECT current_status FROM raw_status WHERE order_id=?", (ORDER_A,)
        ).fetchone()
        c05 = (
            r1_issue is not None and r1_issue["admitted"] == 1
            and r2_reopen is not None and r2_reopen["admitted"] == 1
            and recv_a == 1 and status_a is not None and status_a["current_status"] == "REOPENED"
        )
        add("C05", "R1/R2 各查各的真实状态票，接收表与状态表均含 A",
            c05,
            f"R1 采用 TKT-A-ISSUE1(admitted={r1_issue['admitted'] if r1_issue else None}); "
            f"R2 采用 TKT-A-REOPEN(admitted={r2_reopen['admitted'] if r2_reopen else None}); "
            f"接收表行={recv_a}; 状态表={status_a['current_status'] if status_a else None}")

        # C06 B：审核证明迟到，R1 待审核不计真结，R2 真正已结 220
        b1 = _snap(conn, R1, ORDER_B)
        b2 = _snap(conn, R2, ORDER_B)
        b1_used = _ticket_ids(b1.get("used_ticket_ids", "[]"))
        b2_used = _ticket_ids(b2.get("used_ticket_ids", "[]"))
        c06 = (
            b1.get("state_class") == "CLOSED_PENDING_AUDIT"
            and b1.get("true_closed_minutes") == 0
            and "TKT-B-AUDIT" not in b1_used
            and (b1.get("missing_closure_evidence") or "").startswith("AUDIT_PROOF:TKT-B-AUDIT")
            and b2.get("state_class") == "TRUE_CLOSED"
            and b2.get("true_closed_minutes") == 220
            and "TKT-B-AUDIT" in b2_used
        )
        add("C06", "工单 B：迟到审核证明区分待审与真正已结 220 分钟",
            c06,
            f"R1={b1.get('state_class')}/true={b1.get('true_closed_minutes')}/missing={b1.get('missing_closure_evidence')}; "
            f"R2={b2.get('state_class')}/true={b2.get('true_closed_minutes')}")

        # C07 迟签清单与延迟分钟
        late_r1 = {
            r["ticket_id"]: dict(r)
            for r in conn.execute("SELECT * FROM v_late_tickets WHERE release_id=?", (R1,)).fetchall()
        }
        reopen_late = late_r1.get("TKT-A-REOPEN")
        audit_late = late_r1.get("TKT-B-AUDIT")
        c07 = (
            reopen_late is not None and float(reopen_late["delay_minutes_vs_signoff"]) == 140
            and audit_late is not None and float(audit_late["delay_minutes_vs_signoff"]) == 1335
            and "R2" in (reopen_late["same_business_codes_admitting"] or "")
        )
        add("C07", "迟签镜头：重开票晚 140 分钟、审核证明晚 1335 分钟",
            c07,
            f"A-REOPEN={None if reopen_late is None else reopen_late['delay_minutes_vs_signoff']}min "
            f"admit_by={None if reopen_late is None else reopen_late['same_business_codes_admitting']}; "
            f"B-AUDIT={None if audit_late is None else audit_late['delay_minutes_vs_signoff']}min")

        # C08 被排除的在途
        excl = conn.execute(
            "SELECT * FROM v_excluded_intransit WHERE release_id=? AND segment_id='SEG-A-2'",
            (R1,),
        ).fetchone()
        c08 = (
            excl is not None
            and excl["excluded_in_transit_minutes"] == 180
            and R2 in (excl["releases_including_segment"] or "")
        )
        add("C08", "被排除在途：R1 漏掉 SEG-A-2 的 180 分钟，R2 纳入",
            c08,
            f"row={dict(excl) if excl else None}")

        # C09 指标口径区分
        m1 = dict(_one(conn, "SELECT * FROM snap_release_metrics WHERE release_id=?", (R1,)))
        m2 = dict(_one(conn, "SELECT * FROM snap_release_metrics WHERE release_id=?", (R2,)))
        c09 = (
            m1["true_closed_minutes"] >= 120
            and a1["true_closed_minutes"] == 120
            and a2["true_closed_minutes"] == 0
            and m1["excluded_segment_minutes"] == 180
            and m2["excluded_segment_minutes"] == 0
            and m2["true_closed_minutes"] >= 220
        )
        add("C09", "指标分离：已结耗时 / 在途分钟 / 排除段各算各的",
            c09,
            f"R1 true_closed_min={m1['true_closed_minutes']} excluded={m1['excluded_segment_minutes']} "
            f"in_transit_min={m1['in_transit_minutes']}; R2 true_closed_min={m2['true_closed_minutes']} "
            f"excluded={m2['excluded_segment_minutes']} in_transit_min={m2['in_transit_minutes']}")

        # C10 R3 其它时间段旧版内容独立且正确
        e3 = _snap(conn, R3, "WO-20261125-005")
        f3 = _snap(conn, R3, "WO-20261124-011")
        a3 = _snap(conn, R3, ORDER_A)
        c10 = (
            e3.get("state_class") == "TRUE_CLOSED" and e3.get("true_closed_minutes") == 80
            and f3.get("state_class") == "TRUE_CLOSED" and f3.get("true_closed_minutes") == 150
            and a3.get("state_class") == "NOT_OPENED"
        )
        add("C10", "R3 另一时间段旧版保持自己的截止口径（E=80/F=150，A 未接收）",
            c10,
            f"E3={e3.get('state_class')}/{e3.get('true_closed_minutes')}; "
            f"F3={f3.get('state_class')}/{f3.get('true_closed_minutes')}; A3={a3.get('state_class')}")

        # C11 旧查询（仅当前已结状态表）的行为与缺陷
        legacy_a = conn.execute(
            "SELECT COUNT(*) c FROM v_legacy_current_panel WHERE order_id=?", (ORDER_A,)
        ).fetchone()["c"]
        legacy_b = conn.execute(
            "SELECT legacy_closed_minutes FROM v_legacy_current_panel WHERE order_id=?",
            (ORDER_B,),
        ).fetchone()
        legacy_count = conn.execute("SELECT COUNT(*) c FROM v_legacy_current_panel").fetchone()["c"]
        legacy_total = conn.execute(
            "SELECT COALESCE(SUM(legacy_closed_minutes),0) t FROM v_legacy_current_panel"
        ).fetchone()["t"]
        c11 = legacy_a == 0 and legacy_b is not None and legacy_b["legacy_closed_minutes"] == 220 and legacy_count == 12 and legacy_total == 1965
        add("C11", "旧查询复刻：只含当前 CLOSED（12 单/1965 分钟），重开的 A 被剔除",
            c11,
            f"A 在旧面板行数={legacy_a}; B 旧口径={None if legacy_b is None else legacy_b['legacy_closed_minutes']}; "
            f"单数={legacy_count}; 已结耗时合计={legacy_total}")

        # C15 面板症状桥：已结变短 / 在途变多的量化对账
        bridge = dict(_one(conn, "SELECT * FROM v_panel_bridge"))
        c15 = (
            bridge["legacy_now_closed_minutes"] == 1965
            and bridge["legacy_now_closed_orders"] == 12
            and bridge["current_reopened_orders"] == 1
            and bridge["r1_true_closed_minutes"] == 1475
            and bridge["r2_true_closed_minutes"] == 1575
            and bridge["r1_intransit_minutes"] == 500
            and bridge["r2_intransit_minutes"] == 680
            and bridge["r1_excluded_intransit_minutes"] == 180
            and bridge["r2_excluded_intransit_minutes"] == 0
        )
        add("C15", "面板桥接：旧口径 1965min 剔除重开 A；同业务时点在途 500→680（含被排除 180）",
            c15, json.dumps(bridge, ensure_ascii=False, sort_keys=True))

        # C12 清单摘要与重算一致（快照未被悄悄改动）
        mismatches = []
        for rel in (R1, R2, R3):
            stored = conn.execute(
                "SELECT snapshot_digest FROM release_manifest WHERE release_id=?", (rel,)
            ).fetchone()["snapshot_digest"]
            recomputed = core.release_snapshot_digest(conn, rel)
            if stored != recomputed:
                mismatches.append(rel)
        add("C12", "发布清单摘要与物化快照一致（旧版可校验冻结）",
            not mismatches, f"不一致 release={mismatches}" if mismatches else "R1/R2/R3 digest 均匹配")
    finally:
        conn.close()

    if shard_dir is not None:
        checks.extend(run_shard_checks(shard_dir))
    return checks


def run_shard_checks(shard_dir: Path) -> list[Check]:
    checks: list[Check] = []
    d01 = shard_dir / "dept_d01.db"
    d02 = shard_dir / "dept_d02.db"
    if not d01.exists() or not d02.exists():
        checks.append(Check("C13", "部门分片库存在", False, f"缺少 {d01} 或 {d02}"))
        return checks

    c1 = core.connect(d01)
    try:
        a_in_d01 = c1.execute(
            "SELECT COUNT(*) c FROM work_orders WHERE order_id=?", (ORDER_A,)
        ).fetchone()["c"]
        d01_depts = [r[0] for r in c1.execute("SELECT DISTINCT department_id FROM tickets").fetchall()]
        plan = c1.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM snap_order_state WHERE release_id=? AND order_id=?",
            (R1, ORDER_A),
        ).fetchall()
        plan_text = " | ".join(r[-1] for r in plan)
        indexed = "PRIMARY KEY" in plan_text or "USING INDEX" in plan_text or "USING COVERING" in plan_text
    finally:
        c1.close()

    c2 = core.connect(d02)
    try:
        a_in_d02 = c2.execute(
            "SELECT COUNT(*) c FROM work_orders WHERE order_id=?", (ORDER_A,)
        ).fetchone()["c"]
        d02_has_d01 = c2.execute(
            "SELECT COUNT(*) c FROM tickets WHERE department_id='D01'"
        ).fetchone()["c"]
    finally:
        c2.close()

    ok = a_in_d01 == 1 and a_in_d02 == 0 and d02_has_d01 == 0 and indexed and set(d01_depts) <= {"D01"}
    checks.append(Check(
        "C13", "部门分片隔离且点查走主键/索引（不读无关部门整卷）",
        ok,
        f"D01 分片含 A={a_in_d01}; D02 分片含 A={a_in_d02} 且 D01 票={d02_has_d01}; "
        f"D01 分片票部门集合={sorted(d01_depts)}; 点查计划: {plan_text}",
    ))
    return checks


def run_recheck_immutability_check(db_path: Path) -> Check:
    """在临时副本上执行局部复查，验证 R1-R3 摘要不变、R4 只增不改。"""
    with tempfile.TemporaryDirectory(prefix="wd-recheck-") as tmp:
        tmp_db = Path(tmp) / "copy.db"
        core.copy_database(Path(db_path), tmp_db)
        report = core.apply_recheck(tmp_db)
        conn = core.connect(tmp_db)
        try:
            r4_a = _snap(conn, R4, ORDER_A)
            r4_a_ok = (
                r4_a.get("state_class") == "IN_TRANSIT"
                and r4_a.get("open_segment_minutes") == 180
            )
            r4_exists = conn.execute(
                "SELECT COUNT(*) c FROM releases WHERE release_id=?", (R4,)
            ).fetchone()["c"]
            r4_usage = conn.execute(
                "SELECT COUNT(*) c FROM snap_ticket_usage WHERE release_id=?", (R4,)
            ).fetchone()["c"]
        finally:
            conn.close()
    ok = report["all_old_unchanged"] and r4_exists == 1 and r4_a_ok and r4_usage > 0
    detail = (
        f"old_unchanged={report['all_old_unchanged']} "
        f"per_release={report['old_releases_unchanged']}; "
        f"R4 exists={r4_exists}, R4/A state={r4_a.get('state_class')} "
        f"open={r4_a.get('open_segment_minutes')}, usage_rows={r4_usage}"
    )
    return Check("C14", "局部复查只追加 R4，其它时间段旧版摘要不变", ok, detail)


def order_trace(db_path: Path, order_id: str) -> dict[str, Any]:
    conn = core.connect(Path(db_path))
    try:
        board = [
            dict(r)
            for r in conn.execute(
                "SELECT release_id, release_code, release_label, business_cutoff_at, "
                "evidence_cutoff_at, state_class, state_label, latest_status, "
                "closed_segment_minutes, open_segment_minutes, true_closed_minutes, "
                "sla_result, promise_minutes, missing_closure_evidence, used_ticket_ids "
                "FROM v_release_board WHERE order_id=? ORDER BY business_cutoff_at, evidence_cutoff_at",
                (order_id,),
            ).fetchall()
        ]
        provenance = [
            dict(r)
            for r in conn.execute(
                "SELECT release_code, ticket_id, ticket_kind_label, source_table, "
                "source_row_id, biz_at, evidence_at, status_value, admitted, decision, used_for, title "
                "FROM v_ticket_provenance WHERE order_id=? ORDER BY release_code, ticket_id, used_for",
                (order_id,),
            ).fetchall()
        ]
        plan = [
            r[-1]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM snap_order_state "
                "WHERE release_id='REL-20261202-NOON' AND order_id=?",
                (order_id,),
            ).fetchall()
        ]
        return {"order_id": order_id, "versions": board, "provenance": provenance,
                "query_plan": plan}
    finally:
        conn.close()
