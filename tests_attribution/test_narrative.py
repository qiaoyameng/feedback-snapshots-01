"""题目叙事场景：换组、晚报、局部更正先到与同权证据相撞。"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporal_attribution import (
    GroupWarrant,
    Ledger,
    Publisher,
    RelationReport,
    SegmentStatus,
)

T0 = datetime(2026, 1, 1, 0, 0, 0)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def _build_ledger() -> Ledger:
    ledger = Ledger(authorized_sources=frozenset({"registry", "ops-desk"}))

    # 甲件：关系 R-1 每个整点有一次测量，覆盖 00:00 起三天
    for hour in range(72):
        ledger.ingest(
            RelationReport(
                doc_id=f"obs-R1-{hour:03d}",
                relation_id="R-1",
                measured_at=T0 + hour * HOUR,
                issued_at=T0 + hour * HOUR + HOUR,
                source="telemetry",
            )
        )

    # 乙件 W-A：号码原归“甲组”，有效期第一天，签发于 1 日 02:00
    ledger.ingest(
        GroupWarrant(
            doc_id="W-A",
            relation_id="R-1",
            group_name="甲组",
            valid_from=T0,
            valid_to=T0 + DAY,
            issued_at=T0 + 2 * HOUR,
            source="registry",
        )
    )

    # 号码换组：乙件 W-B 归“乙组”，有效期自第二天起，开放末端
    ledger.ingest(
        GroupWarrant(
            doc_id="W-B",
            relation_id="R-1",
            group_name="乙组",
            valid_from=T0 + DAY,
            valid_to=None,
            issued_at=T0 + DAY + HOUR,
            source="registry",
        )
    )

    # 上一班的晚报：另一份件 W-C 也把换组初期归到“乙组”（同组佐证），
    # 有效期在次日 06:00 截止，不覆盖后续更正窗口
    ledger.ingest(
        GroupWarrant(
            doc_id="W-C",
            relation_id="R-1",
            group_name="乙组",
            valid_from=T0 + DAY,
            valid_to=T0 + DAY + 6 * HOUR,
            issued_at=T0 + 2 * DAY,
            source="ops-desk",
        )
    )
    return ledger


def test_baseline_attribution_follows_real_business_timeline() -> None:
    publisher = Publisher(_build_ledger())
    version = publisher.publish(T0 + 3 * DAY)

    status, group, docs = version.group_at("R-1", T0 + HOUR)
    assert status is SegmentStatus.ATTRIBUTED
    assert group == "甲组"
    assert docs == ("W-A",)

    status, group, docs = version.group_at("R-1", T0 + DAY + HOUR)
    assert status is SegmentStatus.ATTRIBUTED
    assert group == "乙组"
    assert frozenset(docs) == frozenset({"W-B", "W-C"})


def test_late_arriving_correction_only_touches_its_window() -> None:
    ledger = _build_ledger()
    publisher = Publisher(ledger)
    v1 = publisher.publish(T0 + 3 * DAY)

    # 首版发布之后局部更正 W-D 才到：只改 W-B 的 [次日 06:00, 次日 12:00)
    correction = GroupWarrant(
        doc_id="W-D",
        relation_id="R-1",
        group_name="丙组",
        valid_from=T0 + DAY + 6 * HOUR,
        valid_to=T0 + DAY + 12 * HOUR,
        issued_at=T0 + 4 * DAY,
        source="registry",
        corrects_doc_id="W-B",
    )
    assert ledger.ingest(correction) is True
    v2 = publisher.publish(T0 + 4 * DAY + HOUR)

    # 更正区间之外的旧时段原样保留
    assert v2.group_at("R-1", T0 + HOUR)[1] == "甲组"
    assert v2.group_at("R-1", T0 + DAY + HOUR)[1] == "乙组"
    assert v2.group_at("R-1", T0 + 2 * DAY)[1] == "乙组"

    # 更正区间内：W-B 被裁掉，W-D 单独支持丙组
    status, group, docs = v2.group_at("R-1", T0 + DAY + 8 * HOUR)
    assert status is SegmentStatus.ATTRIBUTED
    assert group == "丙组"
    assert docs == ("W-D",)

    # 只有 R-1 被重算，旧版本仍可复核且保留更正前的结论
    assert v2.changed_relations == frozenset({"R-1"})
    assert v1.group_at("R-1", T0 + DAY + 8 * HOUR)[1] == "乙组"


def test_correction_arriving_first_is_deterministic_after_reload() -> None:
    from temporal_attribution import Warehouse, reload_warehouse

    correction = GroupWarrant(
        doc_id="W-D",
        relation_id="R-1",
        group_name="丙组",
        valid_from=T0 + DAY + 6 * HOUR,
        valid_to=T0 + DAY + 12 * HOUR,
        issued_at=T0 + 4 * DAY,
        source="registry",
        corrects_doc_id="W-B",
    )
    ledger = _build_ledger()
    ledger.ingest(correction)

    ordered_docs = ledger.reports("R-1") + ledger.warrants("R-1")
    # 更正件排在被更正件之前：先到的局部更正先挂起、目标到达后自动受理
    reordered = (correction,) + tuple(
        doc for doc in ordered_docs if doc.doc_id != "W-D"
    )
    sources = frozenset({"registry", "ops-desk", "telemetry"})

    ledger_a, result_a = reload_warehouse(
        Warehouse(documents=reordered, authorized_sources=sources)
    )
    ledger_b, result_b = reload_warehouse(
        Warehouse(documents=ordered_docs, authorized_sources=sources)
    )

    assert result_a.accepted_ids == result_b.accepted_ids
    assert ledger_a.has_document("W-D") and ledger_b.has_document("W-D")

    view_a = Publisher(ledger_a).publish(T0 + 5 * DAY).view("R-1")
    view_b = Publisher(ledger_b).publish(T0 + 5 * DAY).view("R-1")
    assert view_a == view_b


def test_equal_weight_conflict_freezes_only_real_overlap() -> None:
    ledger = _build_ledger()

    # W-E 与 W-B 同权但指向“丁组”，仅在次日 10:00-14:00 与现有证据相撞
    ledger.ingest(
        GroupWarrant(
            doc_id="W-E",
            relation_id="R-1",
            group_name="丁组",
            valid_from=T0 + DAY + 10 * HOUR,
            valid_to=T0 + DAY + 14 * HOUR,
            issued_at=T0 + 5 * DAY,
            source="registry",
        )
    )

    publisher = Publisher(ledger)
    version = publisher.publish(T0 + 5 * DAY + HOUR)

    frozen_status, frozen_group, frozen_docs = version.group_at(
        "R-1", T0 + DAY + 11 * HOUR
    )
    assert frozen_status is SegmentStatus.FROZEN_DISPUTE
    assert frozen_group is None
    assert "W-B" in frozen_docs and "W-E" in frozen_docs

    # 相邻非冲突时段照常归属，冻结仅限真实相撞的一段
    assert version.group_at("R-1", T0 + DAY + 9 * HOUR)[1] == "乙组"
    assert version.group_at("R-1", T0 + DAY + 15 * HOUR)[1] == "乙组"

    segments = version.view("R-1")
    frozen = [s for s in segments if s.status is SegmentStatus.FROZEN_DISPUTE]
    assert len(frozen) == 1
    assert frozen[0].valid_from == T0 + DAY + 10 * HOUR
    assert frozen[0].valid_to == T0 + DAY + 14 * HOUR


def test_no_warrant_no_smooth_long_relation() -> None:
    ledger = Ledger()
    for hour in range(24):
        ledger.ingest(
            RelationReport(
                doc_id=f"lonely-{hour}",
                relation_id="R-9",
                measured_at=T0 + hour * HOUR,
                issued_at=T0 + hour * HOUR,
            )
        )
    version = Publisher(ledger).publish(T0 + DAY)
    segments = version.view("R-9")
    assert segments
    assert all(segment.status is SegmentStatus.UNSUPPORTED for segment in segments)
    assert all(segment.group_name is None for segment in segments)


def test_as_of_query_reconstructs_what_was_known_then() -> None:
    def covering(segments, moment):
        return next(segment for segment in segments if segment.covers(moment))

    publisher = Publisher(_build_ledger())
    publisher.publish(T0 + 3 * DAY)

    # 仅 W-A 已签发的知会时刻：其窗口内归属甲组，窗口之外尚无任何已知授权
    early = publisher.view_as_of("R-1", T0 + 3 * HOUR)
    assert covering(early, T0 + HOUR).group_name == "甲组"
    assert covering(early, T0 + 2 * HOUR).status is SegmentStatus.ATTRIBUTED

    # 更晚的知会时刻可以看到换组后的乙组归属（查询时刻在当时已观测域内）
    later = publisher.view_as_of("R-1", T0 + 2 * DAY + HOUR)
    assert covering(later, T0 + 2 * DAY).group_name == "乙组"

    # 当前最新发布版本不受历史时刻复现影响，两个视图可并存
    latest = publisher.latest
    assert latest.group_at("R-1", T0 + DAY + HOUR)[1] == "乙组"
