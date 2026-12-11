"""题目时间线的端到端复现与断言。

时间线：
1. 首轮增量扫表：南区第一页只有 A=4，A 已被下游 ACK，检查点仍停在页首(seq=0)后掉线
2. 停机期间另一连接：撤回南区 A（撤回回执也被下游接收），在北区重建 A 并更正为 7
3. 重开：旧报表读取视图不可恢复，仅凭落库台账重建接续版
"""

from __future__ import annotations

from pathlib import Path

from .engine import (
    DEFAULT_DB_PATH,
    ack_receipt,
    apply_event,
    build_continuity_report,
    get_facts,
    get_history,
    get_receipt,
    get_report,
    get_watermarks,
    list_receipts,
    list_reports,
    open_db,
    publish_facts,
    receipt_no,
    register_receipt,
    save_watermark,
)

BASE_RUN = "R1"
CONT_RUN = "R2"


def _line(tag: str, message: str) -> str:
    return f"[{tag}] {message}"


async def run_scenario(db_path: str | Path = DEFAULT_DB_PATH) -> list[str]:
    path = Path(db_path)
    if path.exists():
        path.unlink()
    transcript: list[str] = []

    def log(tag: str, message: str) -> None:
        line = _line(tag, message)
        transcript.append(line)
        print(line)

    db = await open_db(path)
    try:
        # ---- 停机前的业务事实：南区 A=4、B=6，北区 C=2 ----
        seq_a_south = await apply_event(db, "A", "SOUTH", 4, "UPSERT")
        seq_b = await apply_event(db, "B", "SOUTH", 6, "UPSERT")
        seq_c = await apply_event(db, "C", "NORTH", 2, "UPSERT")
        log("EVENT", f"E{seq_a_south}=A/SOUTH/4 E{seq_b}=B/SOUTH/6 E{seq_c}=C/NORTH/2")

        # ---- 首轮扫表：页大小为 1，第一页只扫到 A 即掉线 ----
        base = await publish_facts(
            db, BASE_RUN, [("A", "SOUTH", 4, seq_a_south)]
        )
        # 检查点停在页首：南区登记为 0，北区尚未开始
        await save_watermark(db, "SOUTH", 0, BASE_RUN)
        log(
            "BASE",
            f"{BASE_RUN} 发布 {len(base.lines)} 行，南区检查点卡在页首 seq=0 后掉线",
        )

        # ---- A 已被下游确认 ----
        rcpt_a = receipt_no(BASE_RUN, "A", seq_a_south)
        await ack_receipt(db, rcpt_a)
        log("ACK", f"下游已接收 {rcpt_a}（南区 A=4）")

        # ---- 停机期间另一连接的两次变更 ----
        seq_withdraw = await apply_event(db, "A", "SOUTH", 0, "WITHDRAW")
        seq_a_north = await apply_event(db, "A", "NORTH", 7, "UPSERT")
        # 撤回也已被下游接收（独立回执号）
        rcpt_withdraw = f"RC-OTHER-A-W{seq_withdraw}"
        await register_receipt(
            db, rcpt_withdraw, "A", "SOUTH", 0, seq_withdraw, "OFFLINE", "ACKED"
        )
        log(
            "OFFLINE",
            f"E{seq_withdraw}=撤回南区A（回执 {rcpt_withdraw} 已 ACK），"
            f"E{seq_a_north}=A/NORTH/7",
        )

        facts = await get_facts(db)
        south_now = sum(q for region, q in facts.values() if region == "SOUTH")
        north_now = sum(q for region, q in facts.values() if region == "NORTH")
        assert south_now == 6, f"当前南区应为 6，实际 {south_now}"
        assert north_now == 9, f"当前北区应为 9，实际 {north_now}"
        log("STATE", f"当前事实：南区合计 {south_now}，北区合计 {north_now}")

        receipts_before = await list_receipts(db)
        assert len(receipts_before) == 2
        assert all(r.status == "ACKED" for r in receipts_before)

        # ---- 重开：旧读取视图无法恢复，从持久化台账接续 ----
        report = await build_continuity_report(
            db, BASE_RUN, CONT_RUN, readable=False
        )
        log("RESUME", f"{CONT_RUN} 由台账重建（readable=False），父轮 {BASE_RUN}")

        kinds = {(line.item_id, line.fact_event_seq): line for line in report.lines}
        carried_a = kinds[("A", seq_a_south)]
        fresh_b = kinds[("B", seq_b)]
        fresh_c = kinds[("C", seq_c)]
        corrected_a = kinds[("A", seq_a_north)]

        assert carried_a.line_kind == "CARRIED" and carried_a.active is False
        assert carried_a.receipt_no == rcpt_a, "沿用行必须复用原回执号"
        assert fresh_b.line_kind == "FRESH" and fresh_b.active is True
        assert fresh_c.line_kind == "FRESH" and fresh_c.active is True
        assert corrected_a.line_kind == "CORRECTION" and corrected_a.active is True
        assert corrected_a.region == "NORTH" and corrected_a.qty == 7
        log(
            "LINES",
            "A/E1=CARRIED(已失效,沿用已发布事实) B=FRESH C=FRESH A/E5=CORRECTION",
        )

        assert report.totals == {"SOUTH": 6, "NORTH": 9}, report.totals
        log("TOTAL", f"接续版合计（仅生效行）：{report.totals}")

        # ---- 回执幂等：不重复扣 A，不重复投递 ----
        receipts_after = await list_receipts(db)
        receipt_nos = {r.receipt_no for r in receipts_after}
        assert rcpt_a in receipt_nos and rcpt_withdraw in receipt_nos
        assert len(receipts_after) == 5, f"应只有 5 笔回执，实际 {len(receipts_after)}"
        acked_a = await get_receipt(db, rcpt_a)
        assert acked_a.status == "ACKED" and acked_a.qty == 4
        withdraw_rows = [r for r in receipts_after if r.fact_event_seq == seq_withdraw]
        assert len(withdraw_rows) == 1 and withdraw_rows[0].status == "ACKED"
        log(
            "RECEIPT",
            f"共 {len(receipts_after)} 笔回执：旧 A 与撤回各 1 笔不重复，"
            "新增 B/C/北区A 各 1 笔，均可按号重查",
        )

        # ---- 同一接续轮重开必须幂等 ----
        report_reopen = await build_continuity_report(
            db, BASE_RUN, CONT_RUN, readable=False
        )
        assert len(report_reopen.lines) == len(report.lines)
        assert len(await list_receipts(db)) == 5
        log("IDEMPOTENT", f"重开 {CONT_RUN} 直接返回已发布版本，回执数不变")

        # ---- 各区后续从哪里接 ----
        watermarks = await get_watermarks(db)
        assert watermarks == {"SOUTH": seq_withdraw, "NORTH": seq_a_north}
        log("WATERMARK", f"各区检查点：{watermarks}")

        # ---- 历史版 A=4 与新版 A=7 都可重开查询 ----
        history_a = await get_history(db, "A")
        assert [(row["qty"], row["carry_status"]) for row in history_a] == [
            (4, "SUPERSEDED"),
            (7, "PUBLISHED"),
        ]
        base_again = await get_report(db, BASE_RUN)
        assert base_again.totals == {"SOUTH": 4}
        assert base_again.lines[0].item_id == "A" and base_again.lines[0].qty == 4
        all_runs = await list_reports(db)
        assert [run.run_id for run in all_runs] == [BASE_RUN, CONT_RUN]
        log(
            "HISTORY",
            "A 的历史版本：E1 qty=4 SUPERSEDED；E5 qty=7 PUBLISHED；"
            f"{BASE_RUN} 原报表仍可查（南区 A=4）",
        )

        log("DONE", "全部断言通过")
        return transcript
    finally:
        await db.close()
