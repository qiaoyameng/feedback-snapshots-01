"""The canonical A/B scenario from the task statement.

Timeline (deterministic, no real sleeping):

1. Batch A v1 is archived first: header total 7, detail rows 3 and 4.
2. QC-A-v1 is dispatched and its worker actually reads the v1 set, obtaining 7.
3. Batch B is archived and its QC passes on its own current version.
4. A's second row is corrected 4 -> 5, producing immutable A-v2 with rows
   3 and 5 (total 8) and a corrected header total 8.
5. QC-A-v2 is dispatched and sits as the mid-flow pending verification.
6. The stale QC-A-v1 pass is delivered first; it is recorded for audit but
   must be refused as authorization for publishing A-v2.
7. Batch B, whose QC has passed, is published independently and read back as
   one coherent header + visible-detail snapshot.
8. QC-A-v2 reads [3, 5], reconciles to 8 against the header and passes;
   only then is A-v2 published as the official current version.
9. A fresh process reopens the SQLite file and performs two independent read
   rounds; historical A-v1, official A-v2 and the pending-verification trail
   are all queryable and the two reads agree.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Callable, Optional

from .errors import VersionAuthorizationError
from .store import DetailLineInput, open_store, report_text

REPORT_DATE = date.today().isoformat()

AMOUNTS_A_V1 = [3, 4]
AMOUNTS_A_V2 = [3, 5]
HEADER_TOTAL_A_V1 = 7
HEADER_TOTAL_A_V2 = 8

B_AMOUNTS = [10, 20]
B_HEADER_TOTAL = 30


def _lines(amounts: list[int]) -> list[DetailLineInput]:
    return [
        DetailLineInput(line_no=index + 1, amount=amount, row_ref=f"row-{index + 1}")
        for index, amount in enumerate(amounts)
    ]


async def run_timeline(
    db_path: str, *, log: Callable[[str], None] = print
) -> dict[str, Any]:
    """Execute the full mandated scenario against ``db_path``."""
    steps: list[str] = []

    def step(message: str) -> None:
        steps.append(message)
        log(message)

    async with open_store(db_path) as store:
        # 1. Archive A-v1: details land in the local SQLite database first.
        step("")
        step("[1] 归档批 A v1：先写明细，再由质检核总量与批头")
        receipt_a1 = await store.record_receipt(
            "A",
            _lines(AMOUNTS_A_V1),
            HEADER_TOTAL_A_V1,
            kind="initial",
            header_ref="A-HEAD-001",
            note="首次接收",
        )
        step(
            f"    接收记录 {receipt_a1['receipt_id']} -> "
            f"{receipt_a1['detail_version_id']} 指纹 "
            f"{receipt_a1['fingerprint'][:16]}… 明细合计 "
            f"{receipt_a1['detail_total']}，批头总量 "
            f"{receipt_a1['declared_total']}"
        )
        persisted_a1 = await store.visible_lines(receipt_a1["detail_version_id"])
        step(f"    本地库实际明细：{[row['amount'] for row in persisted_a1]}")

        # 2. QC-A-v1 is dispatched and genuinely reads the v1 detail set.
        step("[2] 派发质检 QC-A-V1；质检线程真实读取 A-v1 明细集合")
        qc_a1 = await store.dispatch_qc("A", version_no=1)
        read_a1 = await store.read_qc_input(qc_a1["qc_run_id"])
        step(
            f"    QC-A-V1 读到明细 {read_a1['observed_total']} 对平"
            f"（观测合计={read_a1['observed_total']}，批头="
            f"{read_a1['declared_total']}，指纹一致="
            f"{bool(read_a1['fingerprint_match'])}）；结果尚在回程途中"
        )

        # 3. Batch B is archived and its QC completes independently.
        step("[3] 归档批 B v1：明细 [10, 20]，批头总量 30；B 的质检完成")
        receipt_b1 = await store.record_receipt(
            "B",
            _lines(B_AMOUNTS),
            B_HEADER_TOTAL,
            kind="initial",
            header_ref="B-HEAD-001",
            note="首次接收",
        )
        qc_b1 = await store.dispatch_qc("B", version_no=1)
        result_b1 = await store.run_qc(qc_b1["qc_run_id"])
        step(
            f"    QC-B-V1 结果：passed={bool(result_b1['passed'])}，"
            f"观测={result_b1['observed_total']}"
        )

        # 4. Correction of A's second row creates immutable v2.
        step("[4] 补正 A 第二行 4 -> 5：生成新的接收版本 A-v2（旧 v1 原样留库）")
        receipt_a2 = await store.record_receipt(
            "A",
            _lines(AMOUNTS_A_V2),
            HEADER_TOTAL_A_V2,
            kind="correction",
            header_ref="A-HEAD-002",
            note="退回明细补正：第二行 4 更正为 5",
        )
        step(
            f"    接收记录 {receipt_a2['receipt_id']} -> "
            f"{receipt_a2['detail_version_id']} 指纹 "
            f"{receipt_a2['fingerprint'][:16]}… 明细合计 "
            f"{receipt_a2['detail_total']}，批头总量更正为 "
            f"{receipt_a2['declared_total']}"
        )
        old_rows = await store.visible_lines(receipt_a1["detail_version_id"])
        new_rows = await store.visible_lines(receipt_a2["detail_version_id"])
        step(
            f"    旧版 A-v1 仍为 {[row['amount'] for row in old_rows]}；"
            f"新版 A-v2 为 {[row['amount'] for row in new_rows]}"
        )

        # 5. QC-A-v2 is dispatched: the mid-flow pending verification.
        step("[5] 为 A-v2 派发质检 QC-A-V2，状态 pending（中途待核）")
        qc_a2 = await store.dispatch_qc("A", version_no=2)
        step(f"    QC-A-V2 绑定输入集合 {qc_a2['detail_version_id']}")

        # 6. The stale v1 pass comes back first.
        step("[6] 旧版本 QC-A-V1 的通过结果先回来（仍指向 A-D1/[3,4]/7）")
        result_a1 = await store.deliver_qc_result(qc_a1["qc_run_id"])
        step(
            f"    旧结果已留查：{result_a1['qc_result_id']} "
            f"passed={bool(result_a1['passed'])}，"
            f"指纹={result_a1['detail_fingerprint'][:16]}…，"
            f"观测合计={result_a1['observed_total']}"
        )

        # 7a. The stale pass must NOT authorize publishing A-v2.
        step("[7] 尝试用迟到的 QC-A-V1 通过结果发布 A-v2 —— 必须被拒绝")
        blocked: Optional[VersionAuthorizationError] = None
        try:
            await store.publish_version(
                "A",
                detail_version_id=receipt_a2["detail_version_id"],
                qc_run_id=qc_a1["qc_run_id"],
            )
        except VersionAuthorizationError as exc:
            blocked = exc
            step(f"    已拦截切版：{exc}")
        if blocked is None:
            raise AssertionError("旧版 v1 质检通过竟然授权了 A-v2 发布")

        # 7b. The daily report at this moment must not credit A-v2 with pass.
        report_mid = await store.build_daily_report(REPORT_DATE)
        step("    此刻日报投影（按版本绑定质检状态）：")
        for line in report_text(report_mid).splitlines():
            step(line)
        a2_report_mid = next(
            row for row in report_mid if row["detail_version_id"] == "A-D2"
        )
        if a2_report_mid["qc_status"] != "pending":
            raise AssertionError(
                f"补正后 A-v2 应为待核，实际日报状态={a2_report_mid['qc_status']}"
            )

        # 8. Batch B has finished QC and may advance independently, first.
        step("[8] 批 B 质检已通过，独立发布 P-B-V1（不受 A 阻塞影响）")
        pub_b = await store.publish_version(
            "B",
            detail_version_id=receipt_b1["detail_version_id"],
            qc_run_id=qc_b1["qc_run_id"],
        )
        published_b = await store.read_published("B")
        step(
            f"    B 已发布 {pub_b['publication_id']}；发布读回同一版："
            f"批头总量={published_b['batch_header']['declared_total']}，"
            f"可见明细={[row['amount'] for row in published_b['visible_lines']]}，"
            f"版本={published_b['publication']['detail_version_id']}/"
            f"{published_b['publication']['header_version_id']}"
        )

        # 9. A-v2 QC reads the corrected set and reconciles to 8.
        step("[9] QC-A-V2 真实读取 A-v2 明细 [3,5]，按总量 8 对平")
        read_a2 = await store.read_qc_input(qc_a2["qc_run_id"])
        step(
            f"    观测合计={read_a2['observed_total']}，"
            f"批头总量={read_a2['declared_total']}，"
            f"指纹一致={bool(read_a2['fingerprint_match'])}，"
            f"总量对平={bool(read_a2['total_match'])}"
        )
        result_a2 = await store.deliver_qc_result(qc_a2["qc_run_id"])
        if not result_a2["passed"]:
            raise AssertionError("A-v2 按 8 对平后质检应当通过")
        step(f"    QC-A-V2 结果：{result_a2['qc_result_id']} 通过")

        # 10. Only now switch A to official v2.
        step("[10] v2 对平完成，用 QC-A-V2 授权切换 A -> 正式 v2")
        pub_a2 = await store.publish_version(
            "A",
            detail_version_id=receipt_a2["detail_version_id"],
            qc_run_id=qc_a2["qc_run_id"],
        )
        published_a = await store.read_published("A")
        step(
            f"    A 已发布 {pub_a2['publication_id']}（status={pub_a2['status']}）；"
            f"发布读回同一版批头+可见明细：批头总量="
            f"{published_a['batch_header']['declared_total']}，"
            f"明细={[row['amount'] for row in published_a['visible_lines']]}，"
            f"明细版本={published_a['publication']['detail_version_id']}，"
            f"批头版本={published_a['publication']['header_version_id']}，"
            f"授权质检={published_a['publication']['qc_run_id']}"
        )

        # Final daily report.
        report_final = await store.build_daily_report(REPORT_DATE)
        step("    终态日报：")
        for line in report_text(report_final).splitlines():
            step(line)

    return {
        "db_path": db_path,
        "report_date": REPORT_DATE,
        "receipt_a1": receipt_a1,
        "receipt_a2": receipt_a2,
        "receipt_b1": receipt_b1,
        "qc_a1": qc_a1,
        "qc_a2": qc_a2,
        "qc_b1": qc_b1,
        "result_a1": result_a1,
        "result_a2": result_a2,
        "result_b1": result_b1,
        "publication_a2": pub_a2,
        "publication_b1": pub_b,
        "blocked_error": str(blocked),
        "steps": steps,
    }


def _check(failures: list[str], condition: bool, message: str) -> None:
    if not condition:
        failures.append(message)


async def verify_after_restart(
    db_path: str,
    *,
    rounds: int = 2,
    report_date: Optional[str] = None,
    log: Callable[[str], None] = print,
) -> list[str]:
    """Reopen the database as a fresh process would and read results twice.

    Each round opens a brand-new aiosqlite connection/store. The two JSON
    snapshots must be identical and every mandated record must be queryable.
    Returns the list of failure messages (empty means all checks passed).
    """
    report_date = report_date or REPORT_DATE
    failures: list[str] = []
    snapshots: list[dict[str, Any]] = []

    for round_index in range(1, rounds + 1):
        log("")
        log(f"=== 重启后读取第 {round_index}/{rounds} 轮（全新 aiosqlite 连接）===")
        async with open_store(db_path) as store:
            snapshot = await store.verification_snapshot(report_date)
        snapshots.append(snapshot)
        log(f"    第 {round_index} 轮读取完成：批次={sorted(snapshot['batches'])}")

    if rounds >= 2:
        first_json = json.dumps(snapshots[0], sort_keys=True, ensure_ascii=False)
        second_json = json.dumps(snapshots[1], sort_keys=True, ensure_ascii=False)
        _check(
            failures,
            first_json == second_json,
            "两次重启后读取的结果不一致（持久化/读取不稳定）",
        )
        log("    两次独立读取结果完全一致")

    snap = snapshots[0]
    batches = snap["batches"]
    _check(failures, set(batches) == {"A", "B"}, f"应只有批次 A、B，实际 {set(batches)}")
    if failures:
        for failure in failures:
            log(f"    [FAIL] {failure}")
        return failures

    batch_a = batches["A"]
    batch_b = batches["B"]
    history_a = {item["version_no"]: item for item in batch_a["history"]}
    history_b = {item["version_no"]: item for item in batch_b["history"]}

    # ---- Historical A-v1: rows [3,4], stale passing QC bound to A-D1 ----
    v1 = history_a.get(1)
    _check(failures, v1 is not None, "查询不到历史 A-v1 版本记录")
    if v1 is not None:
        amounts_v1 = [row["amount"] for row in v1["visible_lines"]]
        _check(failures, amounts_v1 == AMOUNTS_A_V1,
               f"A-v1 明细应为 {AMOUNTS_A_V1}，实际 {amounts_v1}")
        _check(failures, v1["detail_version"]["total_amount"] == HEADER_TOTAL_A_V1,
               "A-v1 明细合计应为 7")
        _check(failures, v1["batch_header"]["declared_total"] == HEADER_TOTAL_A_V1,
               "A-v1 批头总量应为 7")
        qc_runs_v1 = v1["qc_runs"]
        _check(failures, len(qc_runs_v1) == 1, "A-v1 应保留一条质检记录")
        qc_v1 = qc_runs_v1[0] if qc_runs_v1 else {}
        result_v1 = qc_v1.get("result") or {}
        _check(failures, qc_v1.get("qc_run_id") == "QC-A-V1",
               "A-v1 质检记录 id 应为 QC-A-V1")
        _check(failures, qc_v1.get("detail_version_id") == "A-D1",
               "QC-A-V1 必须指向真实读过的 A-D1 明细集合")
        _check(failures, qc_v1.get("status") == "passed",
               "迟到的 A-v1 通过结果应作为历史结果保留为 passed")
        _check(failures, result_v1.get("passed") == 1,
               "A-v1 qc_results 应有通过记录")
        _check(failures, result_v1.get("observed_total") == 7,
               "A-v1 质检观测合计应为 7")
        v1_fingerprint = v1["detail_version"]["fingerprint"]
        _check(failures, result_v1.get("detail_fingerprint") == v1_fingerprint,
               "A-v1 结果指纹必须等于 A-D1 指纹")
        _check(failures, v1.get("publication") is None,
               "A-v1 从未被发布为正式版本（旧结果不得授权切版）")
        log(
            f"    [历史 v1] A-D1 明细={amounts_v1} 批头=7；"
            f"QC-A-V1 passed 观测=7 指纹绑定 A-D1（留查，未发布）"
        )

    # ---- Official A-v2: active publication with same-version header+rows ----
    published_a = batch_a.get("published")
    _check(failures, batch_a.get("current_publication_id") == "P-A-V2",
           f"A 当前指针应为 P-A-V2，实际 {batch_a.get('current_publication_id')}")
    _check(failures, published_a is not None, "读不到 A 的正式发布快照")
    if published_a is not None:
        pub = published_a["publication"]
        header = published_a["batch_header"]
        detail = published_a["detail_version"]
        amounts_v2 = [row["amount"] for row in published_a["visible_lines"]]
        _check(failures, pub["publication_id"] == "P-A-V2",
               "正式发布应为 P-A-V2")
        _check(failures, pub["status"] == "active", "P-A-V2 应为 active")
        _check(failures, pub["detail_version_id"] == "A-D2",
               "P-A-V2 必须指向 A-D2")
        _check(failures, pub["header_version_id"] == "A-H2",
               "P-A-V2 必须指向同一版批头 A-H2")
        _check(failures, pub["qc_run_id"] == "QC-A-V2",
               "P-A-V2 的授权质检必须是 QC-A-V2，而不是迟到的 QC-A-V1")
        _check(failures, amounts_v2 == AMOUNTS_A_V2,
               f"正式 A-v2 可见明细应为 {AMOUNTS_A_V2}，实际 {amounts_v2}")
        _check(failures, header["declared_total"] == HEADER_TOTAL_A_V2,
               "正式 A-v2 批头总量应为 8")
        _check(failures, detail["total_amount"] == HEADER_TOTAL_A_V2,
               "正式 A-v2 明细合计应为 8")
        _check(failures, pub["fingerprint"] == detail["fingerprint"],
               "发布记录指纹必须等于 A-D2 指纹")
        qc_result_v2 = published_a["qc_result"] or {}
        v2_result_reconciled = qc_result_v2.get("passed") == 1 and qc_result_v2.get("observed_total") == 8
        _check(failures, v2_result_reconciled,
               "A-v2 授权结果应为通过且观测合计 8")
        log(
            f"    [正式 v2] P-A-V2 active：批头 A-H2 总量=8，"
            f"可见明细={amounts_v2}（A-D2），授权 QC-A-V2 观测=8"
        )

    v2 = history_a.get(2)
    if v2 is not None:
        v2_publication_bound = v2["publication"] is not None and v2["publication"]["qc_run_id"] == "QC-A-V2"
        _check(failures, v2_publication_bound,
               "历史视图中 A-v2 的发布授权必须绑定 QC-A-V2")

    # ---- Mid-flow pending verification remains queryable ----
    pending_trail = batch_a.get("midway_pending_trail", [])
    pending_qc_v2 = [
        event for event in pending_trail
        if event.get("qc_run_id") == "QC-A-V2" and event["payload_data"].get("status") == "pending"
    ]
    _check(failures, bool(pending_qc_v2),
           "重启后仍应能查询到 A-v2 中途待核（qc_dispatched/pending）记录")
    input_read_events = [
        event for event in batch_a.get("events", [])
        if event.get("qc_run_id") == "QC-A-V2" and event["event_type"] == "qc_input_read"
    ]
    _check(failures, bool(input_read_events),
           "重启后应能查询到 QC-A-V2 真实读取明细集合的事件")
    if pending_qc_v2:
        event = pending_qc_v2[0]
        log(
            f"    [中途待核] workflow_events#{event['event_id']} "
            f"{event['event_type']} QC-A-V2 status=pending "
            f"at {event['occurred_at']}（状态变迁留痕，可查询）"
        )

    # ---- Batch B advanced independently and was published before A-v2 ----
    published_b = batch_b.get("published")
    _check(failures, batch_b.get("current_publication_id") == "P-B-V1",
           f"B 当前指针应为 P-B-V1，实际 {batch_b.get('current_publication_id')}")
    if published_b is not None:
        amounts_b = [row["amount"] for row in published_b["visible_lines"]]
        _check(failures, amounts_b == B_AMOUNTS,
               f"B 明细应为 {B_AMOUNTS}，实际 {amounts_b}")
        _check(failures, published_b["batch_header"]["declared_total"] == B_HEADER_TOTAL,
               "B 批头总量应为 30")
        _check(failures, published_b["publication"]["qc_run_id"] == "QC-B-V1",
               "B 发布应绑定 QC-B-V1")
        log(
            f"    [独立批次 B] P-B-V1 active：批头=30，明细={amounts_b}，"
            "A 被阻塞期间 B 已先行发布"
        )
    b_v1 = history_b.get(1)
    _check(failures, b_v1 is not None and b_v1["publication"] is not None,
           "B-v1 历史与发布记录应可查询")

    # Durable ordering proof: B's publication event precedes A-v2's switch.
    all_events = []
    for batch in snapshots[0]["batches"].values():
        all_events.extend(batch.get("events", []))
    pub_events = {
        event["publication_id"]: event["event_id"]
        for event in all_events
        if event["event_type"] == "version_published" and event.get("publication_id")
    }
    _check(failures, "P-B-V1" in pub_events and "P-A-V2" in pub_events,
           "事件流中应同时存在 P-B-V1 与 P-A-V2 发布事件")
    if "P-B-V1" in pub_events and "P-A-V2" in pub_events:
        _check(failures, pub_events["P-B-V1"] < pub_events["P-A-V2"],
               "B 的发布事件应早于 A-v2 切版事件（别的批先前进）")
        log(
            f"    [顺序留痕] P-B-V1 事件#{pub_events['P-B-V1']} 早于 "
            f"P-A-V2 事件#{pub_events['P-A-V2']}"
        )

    # ---- Daily report projection after restart ----
    report_rows = {
        (row["batch_id"], row["version_no"]): row for row in snap["report"]
    }
    mid_a1 = report_rows.get(("A", 1))
    mid_a2 = report_rows.get(("A", 2))
    row_b1 = report_rows.get(("B", 1))
    mid_a1_ok = mid_a1 is not None and mid_a1["qc_status"] == "passed" and mid_a1["published"] == 0
    mid_a2_ok = mid_a2 is not None and mid_a2["qc_status"] == "passed" and mid_a2["qc_run_id"] == "QC-A-V2" and mid_a2["published"] == 1
    row_b1_ok = row_b1 is not None and row_b1["qc_status"] == "passed" and row_b1["published"] == 1
    _check(failures, mid_a1_ok,
           "日报中 A-v1 应为 passed 且未发布")
    _check(failures, mid_a2_ok,
           "日报中正式 A-v2 必须凭 QC-A-V2 显示 passed+已发布")
    _check(failures, row_b1_ok,
           "日报中 B-v1 应为 passed+已发布")
    if mid_a2 is not None:
        log(
            f"    [日报] A-v2 通过来源={mid_a2['qc_run_id']} "
            f"指纹={str(mid_a2['qc_fingerprint'])[:16]}…（与 A-D2 绑定，"
            "未借用 QC-A-V1）"
        )

    if failures:
        log("")
        log(f"校验未通过，共 {len(failures)} 项：")
        for failure in failures:
            log(f"  - {failure}")
    else:
        log("")
        log("全部重启后读取校验通过：历史 v1、正式 v2、中途待核均可查询，"
            "且两次读取一致。")

    return failures


async def run_demo(db_path: str) -> dict[str, Any]:
    """Run the timeline and the in-process restart-style verification."""
    timeline = await run_timeline(db_path)
    failures = await verify_after_restart(db_path, rounds=2)
    timeline["verify_failures"] = failures
    return timeline
