#!/usr/bin/env python
"""Deterministic end-to-end enactment of the catalog dispatch story.

Run with the standard library only:

    .venv/bin/python scenario_demo.py

It scripts a fake server with response gates so cancellation happens strictly
before responses arrive, walks through every beat of the brief, cross-checks
the coordinator audit against the transport call log, writes
``audit_report.json`` and prints the reconciliation report. It exits non-zero
if any story invariant fails, so it also works as a verifier command.
"""

from __future__ import annotations

import json
import os
import sys
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from catalog_dispatch import CatalogCoordinator, Category, ScriptedTransport, resolve_link  # noqa: E402

BASE_A = "https://catalog-a.example/inventory/"
BASE_B = "https://receiving-b.example/goods/"
REF_DETAIL = "details/63040"
REF_BOTH_CANCEL = "details/7777-both-cancelled"

URL_SHARED = resolve_link(BASE_A, REF_DETAIL)
URL_OTHER_SITE = resolve_link(BASE_B, REF_DETAIL)
URL_BOTH_CANCEL = resolve_link(BASE_A, REF_BOTH_CANCEL)

MATERIAL_SHARED = "物料-甲：共享详情原物料（第一/第二分类同址）"
MATERIAL_OTHER = "物料-乙：收货页相对链接在另一站点解析出的物料"
MATERIAL_LATE = "晚到正文-7777：两边取消后才到达"
MATERIAL_REISSUE = "物料-甲：第二班次第一分类补发"

BODY_SHARED = b"ORIGINAL-MATERIAL-A-63040 shared detail on catalog-a"
BODY_OTHER = b"OTHER-SITE-MATERIAL-B-63040 same relative link on receiving-b"
BODY_LATE = b"LATE-BODY-7777 arrives after both categories cancelled"
BODY_REISSUE = b"REISSUED-MATERIAL-A-63040 second shift reissue"

CATEGORY_DUTY = Category("cat-a-duty", "第一分类·值班（响应前取消）", base_url=BASE_A)
CATEGORY_KEEPER = Category("cat-b-keeper", "第二分类·留守（拿到原物料）", base_url=BASE_A)
CATEGORY_RECEIVER = Category("cat-r-receiving", "收货页·另一站点目录", base_url=BASE_B)
CATEGORY_CANCEL_ONE = Category("cat-c1", "双取消分类一")
CATEGORY_CANCEL_TWO = Category("cat-c2", "双取消分类二")


def build_transport():
    gate_shared = threading.Event()
    gate_late = threading.Event()
    transport = ScriptedTransport()
    transport.script(
        URL_SHARED, body=BODY_SHARED, source=URL_SHARED,
        material=MATERIAL_SHARED, gate=gate_shared,
    )
    transport.script(
        URL_OTHER_SITE, body=BODY_OTHER, source=URL_OTHER_SITE,
        material=MATERIAL_OTHER,
    )
    transport.script(
        URL_BOTH_CANCEL, body=BODY_LATE, source=URL_BOTH_CANCEL,
        material=MATERIAL_LATE, gate=gate_late,
    )
    transport.script(
        URL_SHARED, body=BODY_REISSUE, source=URL_SHARED,
        material=MATERIAL_REISSUE,
    )
    return transport, gate_shared, gate_late


def run_scenario():
    transport, gate_shared, gate_late = build_transport()
    coordinator = CatalogCoordinator(transport=transport, name="GSB1109-PERSONAL-63040")
    shift_one = coordinator.current_shift

    checks = []

    def check(name, condition, detail=""):
        checks.append((name, bool(condition), detail))
        if not condition:
            raise AssertionError("CHECK FAILED: %s %s" % (name, detail))

    print("解析得到的两个详情地址：")
    print("  共享详情（目录A） :", URL_SHARED)
    print("  相对链接（收货页B）:", URL_OTHER_SITE)
    print("  双取消晚到地址    :", URL_BOTH_CANCEL)
    print()

    # Beat 1+2: two categories await the same address; duty side cancels early.
    sub_duty = coordinator.request(CATEGORY_DUTY, link=REF_DETAIL)
    sub_keeper = coordinator.request(CATEGORY_KEEPER, link=REF_DETAIL)

    call_shared = transport.wait_for_call(URL_SHARED, timeout=5)
    check("共享地址只发起一次传输调用", call_shared is not None, URL_SHARED)
    job_shared = coordinator.wait_for_started(URL_SHARED, timeout=5)
    check("两个分类合并到同一个原请求",
          sub_duty.job is sub_keeper.job is job_shared)
    check("合并后传输层调用数为 1", transport.call_urls().count(URL_SHARED) == 1,
          str(transport.call_urls()))

    cancelled = sub_duty.cancel("值班一侧在服务器响应到达前取消")
    check("值班分类取消成功", cancelled)
    cancel_duty = coordinator.cancellations[-1]
    check("取消时点记录剩余等待者为 1 且共享请求继续",
          cancel_duty.remaining_waiters == 1 and cancel_duty.shared_request_continued,
          cancel_duty.to_dict())
    check("取消的订阅没有结果", sub_duty.cancelled and sub_duty.result is None)

    # Beat 3: the receiving page carries the same relative link but its catalog
    # is published under another site base -> a different material.
    sub_receiver = coordinator.request(CATEGORY_RECEIVER, link=REF_DETAIL)
    check("相同相对链接在另一站点解析为不同地址",
          sub_receiver.url == URL_OTHER_SITE and URL_OTHER_SITE != URL_SHARED)
    response_other = sub_receiver.wait(timeout=5)
    check("收货页取得另一站点物料",
          response_other is not None and response_other.body == BODY_OTHER,
          getattr(response_other, "body", None))
    source_receiver = coordinator.confirmed_source(CATEGORY_RECEIVER.id)
    check("收货页分类确认来源为乙站点地址",
          source_receiver is not None and source_receiver.url == URL_OTHER_SITE
          and source_receiver.material == MATERIAL_OTHER,
          source_receiver.to_dict() if source_receiver else None)

    # Release the shared response; the keeper is delivered on the original job.
    gate_shared.set()
    response_shared = sub_keeper.wait_result(timeout=5)
    check("留守分类在原请求上收到原物料",
          response_shared is job_shared.response and response_shared.body == BODY_SHARED)
    source_keeper = coordinator.confirmed_source(CATEGORY_KEEPER.id)
    check("第二分类确认共享地址与原物料",
          source_keeper is not None and source_keeper.url == URL_SHARED
          and source_keeper.material == MATERIAL_SHARED)
    check("已取消的值班分类在班次一没有确认来源",
          coordinator.confirmed_source(CATEGORY_DUTY.id) is None)

    # Beat 4: both waiters cancel; the late body must not enter shift 2.
    sub_cancel_one = coordinator.request(CATEGORY_CANCEL_ONE, link=REF_BOTH_CANCEL,
                                         base_url=BASE_A)
    sub_cancel_two = coordinator.request(CATEGORY_CANCEL_TWO, url=URL_BOTH_CANCEL)
    call_late = transport.wait_for_call(URL_BOTH_CANCEL, timeout=5)
    job_late = coordinator.wait_for_started(URL_BOTH_CANCEL, timeout=5)
    check("双取消地址合并为一个请求",
          call_late is not None and sub_cancel_one.job is sub_cancel_two.job is job_late)

    check("双取消-分类一取消", sub_cancel_one.cancel("两边均取消（一）"))
    check("双取消-分类二取消", sub_cancel_two.cancel("两边均取消（二）"))
    late_cancels = [record for record in coordinator.cancellations if record.key == URL_BOTH_CANCEL]
    check("双取消各有时点记录且反映剩余等待者变化",
          len(late_cancels) == 2
          and late_cancels[0].remaining_waiters == 1
          and late_cancels[0].shared_request_continued is True
          and late_cancels[1].remaining_waiters == 0
          and late_cancels[1].shared_request_continued is False,
          [record.to_dict() for record in late_cancels])

    shift_two = coordinator.begin_shift(label="第二班次（新班次）")
    check("新班次已建立且台账为空", shift_two.id == "shift-2"
          and shift_two.fetch_records == [] and shift_two.confirmations == [])

    gate_late.set()
    check("晚到请求最终完成", coordinator.wait_all_jobs(timeout=5))

    check("晚到正文不进入新班次记录（无晚到隔离项）", shift_two.late_bodies == [])
    check("晚到正文不进入新班次确认", shift_two.confirmations == [])
    check("晚到正文不计入新班次请求量", shift_two.request_count == 0)
    orphan = coordinator.orphaned_late_bodies[-1]
    check("晚到正文被隔离并归属原班次",
          orphan.url == URL_BOTH_CANCEL and orphan.originating_shift == shift_one.id,
          orphan.to_dict())
    check("原班次台账保留该晚到隔离记录",
          any(record.url == URL_BOTH_CANCEL for record in shift_one.late_bodies))
    check("两个双取消分类均未确认来源",
          coordinator.confirmed_source(CATEGORY_CANCEL_ONE.id) is None
          and coordinator.confirmed_source(CATEGORY_CANCEL_TWO.id) is None)

    # Beat 5: next shift simultaneously handles duty reissue and the keeper's
    # already-produced result; confirmed relationships persist.
    kept_keeper_result = coordinator.confirmed_result(CATEGORY_KEEPER.id)
    kept_receiver_result = coordinator.confirmed_result(CATEGORY_RECEIVER.id)
    check("第二分类已出结果可直接沿用（无需新请求）",
          kept_keeper_result is not None and kept_keeper_result.body == BODY_SHARED)
    check("收货页乙站点关系同样保持",
          kept_receiver_result is not None and kept_receiver_result.body == BODY_OTHER)

    reissue_thread = threading.Thread(
        target=lambda: None, name="shift2-relationship-channel", daemon=True)
    reissue_thread.start()
    sub_reissue = coordinator.request(CATEGORY_DUTY, link=REF_DETAIL, shift=shift_two)
    response_reissue = sub_reissue.wait_result(timeout=5)
    check("第一分类补发取得新物料",
          response_reissue.body == BODY_REISSUE and response_reissue.url == URL_SHARED)
    reissue_thread.join(timeout=1)

    source_duty_new = coordinator.confirmed_source(CATEGORY_DUTY.id)
    check("第一分类在新班次确认来源且标记补发",
          source_duty_new is not None and source_duty_new.shift_id == "shift-2"
          and source_duty_new.reissued and source_duty_new.url == URL_SHARED,
          source_duty_new.to_dict() if source_duty_new else None)
    check("第二分类的确认关系跨班次保持在班次一",
          coordinator.confirmed_source(CATEGORY_KEEPER.id).shift_id == "shift-1")
    check("收货页分类的确认关系跨班次保持",
          coordinator.confirmed_source(CATEGORY_RECEIVER.id).shift_id == "shift-1")

    audit = coordinator.audit()
    requests_per_shift = audit.requests_per_shift()
    expected_url_sequence = [URL_SHARED, URL_OTHER_SITE, URL_BOTH_CANCEL, URL_SHARED]
    actual_url_sequence = [record.url for record in audit.actual_fetches]
    check("各班次请求量：班次一=3（共享/乙站点/双取消），班次二=1（仅补发地址）",
          requests_per_shift == {"shift-1": 3, "shift-2": 1}, str(requests_per_shift))
    check("实际取数 URL 序列与剧本一致", actual_url_sequence == expected_url_sequence,
          str(actual_url_sequence))
    check("协调器取数日志与传输层调用逐条对应",
          transport.call_urls() == actual_url_sequence,
          "transport=%s audit=%s" % (transport.call_urls(), actual_url_sequence))
    check("新班次唯一新请求对应本轮仍有人等的共享地址且等待者仅第一分类",
          len(shift_two.fetch_records) == 1
          and shift_two.fetch_records[0].url == URL_SHARED
          and shift_two.fetch_records[0].waiters_at_start == [CATEGORY_DUTY.id],
          [record.to_dict() for record in shift_two.fetch_records])
    check("取消时点共 3 条且顺序编号单调",
          len(audit.cancellations) == 3
          and [record.order for record in audit.cancellations] == [1, 2, 3])
    check("所有取消记录都带时间戳与班次",
          all(record.cancelled_at is not None and record.shift_id for record in audit.cancellations))

    report = coordinator.render_report()
    report_path = os.path.join(ROOT, "audit_report.json")
    with open(report_path, "w", encoding="utf-8") as handle:
        json.dump(audit.to_dict(), handle, ensure_ascii=False, indent=2, default=str)

    print(report)
    print()
    print("=" * 64)
    print("SELF-CHECK: %d/%d invariants passed" % (len(checks), len(checks)))
    for name, ok, _ in checks:
        print("  [%s] %s" % ("PASS" if ok else "FAIL", name))
    print("JSON reconciliation written to: %s" % report_path)
    print("KEY NUMBERS: requests_per_shift=%s; total_actual_fetches=%d; "
          "categories_confirmed=%d; cancellations=%d; orphaned_late_bodies=%d"
          % (requests_per_shift, len(audit.actual_fetches),
             len(audit.relationships), len(audit.cancellations),
             len(audit.orphaned_late_bodies)))
    return checks


def main():
    try:
        checks = run_scenario()
    except Exception as exc:  # noqa: BLE001 - demo reports any broken invariant
        print("SCENARIO FAILED: %r" % exc, file=sys.stderr)
        raise
    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        print("Failed checks: %s" % failed, file=sys.stderr)
        return 1
    print("SCENARIO PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
