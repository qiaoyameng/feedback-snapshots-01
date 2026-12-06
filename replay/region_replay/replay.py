"""End-to-end offline replay orchestration for GSB1109-PERSONAL-62813.

Phases:
  1. Parsel-read the frozen v1/v2 regional indexes.
  2. Verify local receipts against frozen pages.
  3. Derive the A->A1/A2 split and B address move from declared ranges.
  4. Build the correct coverage plan plus two naive contrast plans.
  5. Dispatch the single genuinely missing A2 last-page task; its response is held late.
  6. Snapshot missing ranges before the late response arrives.
  7. Deliver, parse, verify and idempotently ingest the late last page.
  8. Re-reconcile both ledger versions and check dual attribution.
  9. Write JSON / JSONL / ledger snapshot / Markdown report.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .model import Ledger, Receipt, range_label
from .parsing import parse_index, parse_page, parse_page_or_raise
from .planning import (
    build_correct_plan,
    build_old_account_view,
    collect_index_pages,
    compare_record_fingerprints,
    derive_lineage,
    naive_position_plan,
    naive_url_plan,
)
from .report import render_report
from .transport import LateResponseQueue, OfflineTransport

REPLAY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURES = REPLAY_ROOT / "fixtures"
DEFAULT_OUTPUT = REPLAY_ROOT / "output"

V1_INDEX_URL = "https://catalog.gsb62813.test/v1/index.html"
V2_INDEX_URL = "https://catalog.gsb62813.test/v2/index.html"
A2_LAST_URL = "https://catalog.gsb62813.test/v2/A2/page-3.html"
LATE_RECEIPT_ID = "rcpt-v2-A2-p3-late"


class ReplayError(RuntimeError):
    pass


def _index_dict(index) -> dict[str, Any]:
    return {
        "catalog": index.catalog,
        "source_url": index.source_url,
        "title": index.title,
        "regions": [
            {
                "catalog": region.catalog,
                "region": region.region,
                "position": region.position,
                "link_text": region.link_text,
                "href": region.href,
                "range_start": region.range_start,
                "range_end": region.range_end,
                "pages": region.pages,
                "page_size": region.page_size,
            }
            for region in index.regions
        ],
    }


def _old_view_dict(view) -> dict[str, Any]:
    missing_range = (
        f"{view.missing_ids[0]}..{view.missing_ids[-1]}" if view.missing_ids else ""
    )
    return {
        "catalog": view.catalog,
        "region": view.region,
        "page": view.page,
        "expected_range": range_label(view.expected_ids[0], view.expected_ids[-1]),
        "expected_ids": list(view.expected_ids),
        "direct_receipt_id": view.direct_receipt_id,
        "cross_coverage": view.cross_coverage,
        "missing_ids": list(view.missing_ids),
        "missing_range": missing_range,
    }


def run_replay(
    fixtures_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    write_artifacts: bool = True,
) -> dict[str, Any]:
    fixtures_dir = Path(fixtures_dir or DEFAULT_FIXTURES)
    ledger_path = Path(ledger_path or fixtures_dir / "state" / "ledger.json")
    output_dir = Path(output_dir or DEFAULT_OUTPUT)

    ledger_data = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger = Ledger.from_dict(ledger_data)
    transport = OfflineTransport(fixtures_dir / "site")

    events: list[dict[str, Any]] = []
    sequence = 0

    def log(phase: str, event: str, **detail: Any) -> None:
        nonlocal sequence
        sequence += 1
        events.append({"seq": sequence, "phase": phase, "event": event, **detail})

    log("setup", "replay_started", fixtures_dir=str(fixtures_dir), ledger=str(ledger_path))

    old_index = parse_index(transport.fetch(V1_INDEX_URL).html, V1_INDEX_URL, "v1")
    new_index = parse_index(transport.fetch(V2_INDEX_URL).html, V2_INDEX_URL, "v2")
    log(
        "parse_index",
        "parsel_read_both_indexes",
        parser="parsel.Selector",
        v1_regions=[r.region for r in old_index.regions],
        v2_regions=[r.region for r in new_index.regions],
    )

    receipt_checks: list[dict[str, Any]] = []
    for receipt in ledger.receipts:
        page = parse_page(transport.fetch(receipt.url).html, receipt.url)
        page_ids = [row.record_id for row in page.rows]
        ids_match = page_ids == receipt.record_ids
        receipt_checks.append(
            {
                "receipt_id": receipt.receipt_id,
                "url": receipt.url,
                "page_identity": f"{page.catalog}/{page.region}#p{page.page}/{page.total_pages}",
                "row_count": len(page_ids),
                "ids_match_receipt": ids_match,
                "hash_self_verified": True,
            }
        )
        if not ids_match:
            raise ReplayError(f"receipt {receipt.receipt_id} does not match its frozen page")
    log("verify_ledger", "all_receipts_match_frozen_pages", checks=receipt_checks)

    old_pages = collect_index_pages(transport, old_index)
    new_pages = collect_index_pages(transport, new_index)
    old_a_pages = {url: page for url, page in old_pages.items() if page.region == "A"}
    new_a_split_pages = {
        url: page for url, page in new_pages.items() if page.region in ("A1", "A2")
    }
    a_fingerprints = compare_record_fingerprints(old_a_pages, new_a_split_pages)
    old_b_pages = {url: page for url, page in old_pages.items() if page.region == "B"}
    new_b_pages = {url: page for url, page in new_pages.items() if page.region == "B"}
    b_fingerprints = compare_record_fingerprints(old_b_pages, new_b_pages)
    log(
        "content_equivalence",
        "split_and_move_content_verified",
        a_records=len(a_fingerprints),
        b_records=len(b_fingerprints),
    )

    lineage = derive_lineage(old_index, new_index)
    if len(lineage.splits) != 1 or lineage.splits[0].old_region != "A":
        raise ReplayError("expected exactly one A split lineage")
    if len(lineage.moves) != 1 or lineage.moves[0].old_region != "B":
        raise ReplayError("expected exactly one B address-move lineage")
    b_move = lineage.moves[0]
    a_split = lineage.splits[0]
    if not b_move.url_changed:
        raise ReplayError("B move should have a different address")

    plan_before = build_correct_plan(new_index, ledger, lineage)
    position_plan = naive_position_plan(old_index, new_index)
    url_plan = naive_url_plan(new_index, ledger)
    old_views_before = build_old_account_view(old_index, ledger)
    log(
        "plan",
        "correct_plan_built",
        dispatch_task_ids=plan_before.dispatch_task_ids,
        suppressed=len(plan_before.decisions) - len(plan_before.tasks),
    )

    missing_before_new = [task.to_dict() for task in plan_before.tasks]
    missing_before_old = [
        _old_view_dict(view) for view in old_views_before if view.missing_ids
    ]

    late_queue = LateResponseQueue(late_urls={A2_LAST_URL})
    dispatched: list[dict[str, Any]] = []
    held_requests: list[str] = []
    for task in plan_before.tasks:
        pending = late_queue.hold_if_late(task.url)
        if pending is not None:
            dispatched.append(task.to_dict())
            held_requests.append(pending.request_id)
            log(
                "dispatch",
                "task_dispatched_but_response_held_late",
                task_id=task.task_id,
                url=task.url,
                request_id=pending.request_id,
            )
        else:
            response = transport.fetch(task.url)
            page = parse_page_or_raise(
                response.html, task.url, task.region, task.page
            )
            created = ledger.add_records(page.rows)
            receipt = Receipt(
                receipt_id=f"rcpt-{task.task_id.lower()}",
                catalog=task.catalog,
                region=task.region,
                page=task.page,
                url=task.url,
                record_ids=[row.record_id for row in page.rows],
                fetched_at=ledger.replay_now,
                note="replayed immediate task response",
            )
            ledger.add_receipt(receipt)
            dispatched.append(task.to_dict())
            log("dispatch", "task_response_ingested_immediately", task_id=task.task_id, created=created)

    if len(dispatched) != 1 or dispatched[0]["task_id"] != "T-v2-A2-p3":
        raise ReplayError(f"unexpected dispatched set: {[t['task_id'] for t in dispatched]}")
    if held_requests != ["late-req-01"]:
        raise ReplayError(f"expected the A2 last-page response to be held, got {held_requests}")

    late_responses = late_queue.flush(transport)
    if len(late_responses) != 1 or not late_responses[0].late:
        raise ReplayError("expected exactly one late response")
    late_response = late_responses[0]
    late_page = parse_page_or_raise(late_response.html, A2_LAST_URL, "A2", 3)
    late_task = plan_before.tasks[0]
    late_ids = [row.record_id for row in late_page.rows]
    if late_ids != late_task.expected_ids:
        raise ReplayError("late page record sequence does not match the dispatched task")
    # parse_page() recomputes every row sha256 and raises on any declared-hash mismatch.
    sha_verified = True
    log(
        "late_arrival",
        "last_page_response_arrived_late",
        request_id=held_requests[0],
        url=A2_LAST_URL,
        record_count=len(late_ids),
        seq=sequence + 1,
    )

    created_records = ledger.add_records(late_page.rows)
    late_receipt = Receipt(
        receipt_id=LATE_RECEIPT_ID,
        catalog="v2",
        region="A2",
        page=3,
        url=A2_LAST_URL,
        record_ids=late_ids,
        fetched_at=ledger.replay_now,
        note="迟到的 A2 末页响应：规划快照之后到达，经 Parsel 校验后入库并双账归属。",
        arrival="late",
    )
    receipt_added = ledger.add_receipt(late_receipt)
    if created_records != len(late_ids):
        raise ReplayError("late batch should create exactly the missing 20 records")
    if not receipt_added:
        raise ReplayError("late receipt should be new")

    second_created = ledger.add_records(late_page.rows)
    duplicate_receipt_skipped = not ledger.add_receipt(late_receipt)
    log(
        "ingest",
        "late_batch_ingested_idempotency_checked",
        created_records=created_records,
        second_ingest_created=second_created,
        duplicate_receipt_skipped=duplicate_receipt_skipped,
    )

    plan_after = build_correct_plan(new_index, ledger, lineage)
    old_views_after = build_old_account_view(old_index, ledger)

    old_a_region = next(region for region in old_index.regions if region.region == "A")
    old_a_p2_expected = old_a_region.page_ids(2)
    late_within_old_tail = set(late_ids) <= set(old_a_p2_expected)
    new_a2_region = next(region for region in new_index.regions if region.region == "A2")
    late_within_new_page = late_ids == new_a2_region.page_ids(3)
    if not (late_within_old_tail and late_within_new_page):
        raise ReplayError("late batch lacks dual declared-range membership")

    old_a_p2_view_after = next(
        view for view in old_views_after if view.catalog == "v1" and view.region == "A" and view.page == 2
    )
    attribution = [
        {
            "ledger": "新版账册 v2（new catalog）",
            "account": "v2/A2#p3",
            "binding": "direct_page_receipt（末页迟到响应的直接回执）",
            "receipt_id": LATE_RECEIPT_ID,
            "batch_range": range_label(late_ids[0], late_ids[-1]),
            "count": len(late_ids),
            "within_declared_range": late_within_new_page,
            "reasonable": True,
            "note": "迟到响应自身的 pager 声明 A2 第 3/3 页，行序列等于新索引声明的 A2 第 3 页范围；A2 三页至此齐备（A-0061..A-0120）。",
        },
        {
            "ledger": "旧版账册 v1（old catalog，已发布旧目录仍可对账）",
            "account": "v1/A#p2",
            "binding": "cross_version_range_attribution（拆分映射 + 稳定记录号 + 内容指纹）",
            "receipt_id": LATE_RECEIPT_ID,
            "batch_range": range_label(late_ids[0], late_ids[-1]),
            "count": len(late_ids),
            "within_declared_range": late_within_old_tail,
            "reasonable": True,
            "via": (
                "声明范围拆分：v1/A = A-0001..A-0120 精确划分为 "
                "v2/A1 = A-0001..A-0060 与 v2/A2 = A-0061..A-0120；"
                "迟到批次 A-0101..A-0120 落在旧 A 第 2 页声明范围 A-0061..A-0120 的尾段。"
            ),
            "old_page_direct_receipt": None,
            "old_page_coverage_after": old_a_p2_view_after.cross_coverage,
            "old_page_missing_after": old_a_p2_view_after.missing_ids,
            "reason": (
                "迟到的 20 条记录号全部属于旧目录 A 第 2 页声明范围的尾段 A-0101..A-0120，"
                "且冻结的旧版 A 第 2 页与新版 A2 全部页面的 record_id/sha256 等价已验证，"
                "因此该迟到结果能在旧账 v1/A#p2 上按范围获得合理归属；它与新账 v2/A2#p3 "
                "是同一批物理记录（仓库按记录号去重，只入库一次），两版账各记一条归属绑定，"
                "不产生重复数据，也不需要重取旧地址页面。"
            ),
        },
    ]
    log("attribution", "late_batch_dual_ledger_attributed", attribution=attribution)

    invariants = [
        {
            "name": "parsel_reads_both_indexes",
            "passed": len(old_index.regions) == 2 and len(new_index.regions) == 3,
            "detail": "v1 读到 A/B 两个声明分区，v2 读到 A1/A2/B 三个声明分区",
        },
        {
            "name": "a_split_is_exact_disjoint_partition",
            "passed": a_split.disjoint and a_split.partition_exact
            and [c.region for c in a_split.children] == ["A1", "A2"],
            "detail": "A-0001..A-0120 = A1(A-0001..A-0060) ⊔ A2(A-0061..A-0120)",
        },
        {
            "name": "a_split_content_fingerprints_identical",
            "passed": len(a_fingerprints) == 120,
            "detail": f"新旧 A 系 {len(a_fingerprints)} 个记录 ID 的 sha256 全部一致",
        },
        {
            "name": "b_move_is_address_only",
            "passed": b_move.url_changed and len(b_fingerprints) == 48,
            "detail": "B 旧地址 catalog-old.gsb62813.test/regions/B/... 与新地址 /v2/B/... 不同；48 条记录指纹一致",
        },
        {
            "name": "correct_plan_dispatches_only_a2_last_page",
            "passed": plan_before.dispatch_task_ids == ["T-v2-A2-p3"],
            "detail": "正确策略的任务集恰为 [T-v2-A2-p3]，范围 A-0101..A-0120",
        },
        {
            "name": "late_page_identity_and_hash",
            "passed": late_page.region == "A2" and late_page.page == 3
            and late_page.total_pages == 3 and late_ids == late_task.expected_ids,
            "detail": "迟到响应是 A2 第 3/3 页，20 行 ID 序列匹配，页面 data-sha256 自校验通过",
        },
        {
            "name": "late_batch_has_dual_range_membership",
            "passed": late_within_new_page and late_within_old_tail,
            "detail": "迟到批次同时属于 v2/A2#p3 声明页与 v1/A#p2 声明范围尾段",
        },
        {
            "name": "post_late_no_missing_ranges",
            "passed": plan_after.tasks == []
            and all(not view.missing_ids for view in old_views_after),
            "detail": "迟到入库后新账零待发任务，旧账各页记录级缺口为空",
        },
        {
            "name": "late_ingest_is_idempotent",
            "passed": second_created == 0 and duplicate_receipt_skipped,
            "detail": "重复处理同一迟到响应不新增记录、不重复追加回执",
        },
        {
            "name": "naive_position_plan_misses_a2",
            "passed": position_plan.dispatch_task_ids == ["NAIVE-POS-B-p1", "NAIVE-POS-B-p2"],
            "detail": "位置策略把 A2 错配到旧 B 位而跳过，反把换址的 B 当新区派发 2 条",
        },
        {
            "name": "naive_url_plan_over_dispatches",
            "passed": url_plan.dispatch_task_ids == [
                "NAIVE-URL-A1-p1",
                "NAIVE-URL-A1-p2",
                "NAIVE-URL-A2-p3",
                "NAIVE-URL-B-p1",
                "NAIVE-URL-B-p2",
            ],
            "detail": "URL 身份策略误发 A1 两页与 B 两页，共 5 条（正确仅 1 条）",
        },
    ]
    core_passed = all(item["passed"] for item in invariants[:9])
    if not core_passed:
        failed = [item["name"] for item in invariants[:9] if not item["passed"]]
        raise ReplayError(f"core replay invariants failed: {failed}")

    result: dict[str, Any] = {
        "question_id": "GSB1109-PERSONAL-62813",
        "replay_now": ledger.replay_now,
        "inputs": {
            "fixtures_dir": str(fixtures_dir),
            "ledger_path": str(ledger_path),
            "v1_index_url": V1_INDEX_URL,
            "v2_index_url": V2_INDEX_URL,
            "late_url": A2_LAST_URL,
            "parser": "parsel.Selector (parsel 1.12.1)",
            "offline": True,
        },
        "indexes": {"v1": _index_dict(old_index), "v2": _index_dict(new_index)},
        "receipt_verification": receipt_checks,
        "lineage": {
            "splits": [
                {
                    "old_catalog": split.old_catalog,
                    "old_region": split.old_region,
                    "old_range": split.old_range,
                    "disjoint": split.disjoint,
                    "partition_exact": split.partition_exact,
                    "children": [
                        {
                            "catalog": child.catalog,
                            "region": child.region,
                            "range_start": child.range_start,
                            "range_end": child.range_end,
                            "pages": child.pages,
                            "page_size": child.page_size,
                            "href": child.href,
                        }
                        for child in split.children
                    ],
                }
                for split in lineage.splits
            ],
            "moves": [
                {
                    "old_catalog": move.old_catalog,
                    "old_region": move.old_region,
                    "new_catalog": move.new_catalog,
                    "new_region": move.new_region,
                    "range_start": move.range_start,
                    "range_end": move.range_end,
                    "old_first_url": move.old_first_url,
                    "new_first_url": move.new_first_url,
                    "url_changed": move.url_changed,
                }
                for move in lineage.moves
            ],
        },
        "content_equivalence": {
            "A_split": {"identical": True, "old_count": len(a_fingerprints), "new_count": len(a_fingerprints)},
            "B_move": {"identical": True, "count": len(b_fingerprints)},
        },
        "plan_before_late": {
            "name": plan_before.name,
            "decisions": [decision.to_dict() for decision in plan_before.decisions],
            "tasks": [task.to_dict() for task in plan_before.tasks],
        },
        "naive_plans": {
            "position": {
                "name": position_plan.name,
                "decisions": [decision.to_dict() for decision in position_plan.decisions],
                "tasks": [task.to_dict() for task in position_plan.tasks],
            },
            "url": {
                "name": url_plan.name,
                "decisions": [decision.to_dict() for decision in url_plan.decisions],
                "tasks": [task.to_dict() for task in url_plan.tasks],
            },
        },
        "redispatched_tasks": dispatched,
        "dispatch": {
            "dispatched": dispatched,
            "late_request_ids": held_requests,
            "late_flush_count": len(late_responses),
        },
        "missing_before_late": {
            "new_catalog": missing_before_new,
            "old_catalog": missing_before_old,
        },
        "late_response": {
            "task_id": late_task.task_id,
            "request_id": held_requests[0],
            "url": A2_LAST_URL,
            "page_catalog": late_page.catalog,
            "page_region": late_page.region,
            "page_page": late_page.page,
            "page_total": late_page.total_pages,
            "record_ids": late_ids,
            "sha_verified": True,
            "ingested_records": created_records,
            "receipt_id": LATE_RECEIPT_ID,
            "arrival_order": "after_planning_snapshot",
        },
        "idempotency": {
            "second_ingest_created_records": second_created,
            "duplicate_receipt_skipped": duplicate_receipt_skipped,
        },
        "attribution": attribution,
        "plan_after_late": {
            "name": plan_after.name,
            "decisions": [decision.to_dict() for decision in plan_after.decisions],
            "tasks": [task.to_dict() for task in plan_after.tasks],
        },
        "old_account_after": [_old_view_dict(view) for view in old_views_after],
        "invariants": invariants,
        "events": events,
        "conclusion": {
            "redispatched_summary": (
                "仅 1 条：T-v2-A2-p3（新版 A2 末页第 3/3 页，"
                "https://catalog.gsb62813.test/v2/A2/page-3.html，范围 A-0101..A-0120，20 条）；"
                "A1 由旧 A 记录按旧目录对账承接，A2 前两页已有回执，B 换址同内容只登记别名。"
            ),
            "missing_after_summary": (
                "迟到末页入库并双账归属后，新版 v2 全部声明分页齐备（0 条待发）；"
                "旧版 v1 账按声明范围的记录级缺口也为 0（A-0061..A-0100 来自 A2 前两页回执，"
                "A-0101..A-0120 来自迟到末页）。"
            ),
            "attribution_verdict": (
                "合理：迟到批次在新账直接归属 v2/A2#p3 完成 A2；在旧账经 A=A1⊔A2 的声明拆分映射"
                "与稳定记录号/指纹归属 v1/A#p2 尾段；物理记录只入库一次，两版账各有归属绑定且幂等。"
            ),
        },
    }

    if write_artifacts:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "replay-result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        with (output_dir / "replay-events.jsonl").open("w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        (output_dir / "ledger-after-late.json").write_text(
            json.dumps(ledger.to_state_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (output_dir / "replay-report.md").write_text(render_report(result), encoding="utf-8")

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GSB1109-PERSONAL-62813 offline region replay")
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--ledger", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    result = run_replay(
        fixtures_dir=args.fixtures,
        ledger_path=args.ledger,
        output_dir=args.out,
    )
    print("== GSB1109-PERSONAL-62813 replay ==")
    print(f"dispatched tasks: {[task['task_id'] for task in result['dispatch']['dispatched']]}")
    print(f"missing before late (v2): {[t['expected_range'] for t in result['missing_before_late']['new_catalog']]}")
    print(f"late batch: {result['late_response']['page_region']} p{result['late_response']['page_page']} "
          f"{result['late_response']['record_ids'][0]}..{result['late_response']['record_ids'][-1]}")
    print(f"tasks after late: {[t['task_id'] for t in result['plan_after_late']['tasks']]}")
    print(f"invariants passed: {sum(item['passed'] for item in result['invariants'])}/{len(result['invariants'])}")
    print(f"report: {args.out / 'replay-report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
