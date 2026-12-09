"""Tests for the sharded queue-wait reconciliation and report engine."""

import json
import random
from datetime import date, datetime

import pytest

import joblib
from joblib.queue_report import (
    QueueReportBuilder,
    QueueReportStore,
    build_queue_report,
    parse_event,
)


def dt(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M")


CROSS_DAY_START = "2026-03-10 23:58"
CROSS_DAY_END = "2026-03-11 00:06"


def cross_day_events(with_credential):
    events = [
        {
            "request_id": "REQ-1",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt(CROSS_DAY_START),
        },
        {
            "request_id": "REQ-1",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt(CROSS_DAY_END),
        },
        {
            "request_id": "REQ-1",
            "segment_no": 1,
            "type": "collection_window",
            "start": dt("2026-03-10 23:58"),
            "end": dt("2026-03-10 23:59"),
        },
        {
            "request_id": "REQ-1",
            "segment_no": 1,
            "type": "collection_window",
            "start": dt("2026-03-11 00:05"),
            "end": dt("2026-03-11 00:06"),
        },
        {
            "request_id": "REQ-1",
            "segment_no": 1,
            "type": "gap",
            "start": dt("2026-03-10 23:59"),
            "end": dt("2026-03-11 00:05"),
        },
    ]
    if with_credential:
        events.append(
            {
                "request_id": "REQ-1",
                "segment_no": 1,
                "type": "duration_evidence",
                "start": dt(CROSS_DAY_START),
                "end": dt(CROSS_DAY_END),
            }
        )
    return events


def test_cross_day_wait_with_credential_is_one_eight_minute_record():
    report = build_queue_report(cross_day_events(with_credential=True))

    assert report.daily_valid_minutes == {
        date(2026, 3, 10): 2,
        date(2026, 3, 11): 6,
    }
    assert report.longest_corroborated_wait.minutes == 8
    assert report.longest_corroborated_wait.request_id == "REQ-1"
    assert report.longest_corroborated_wait.start == dt(CROSS_DAY_START)
    assert report.longest_corroborated_wait.end == dt(CROSS_DAY_END)
    assert report.unprovable_intervals == []

    segment = report.segments[0]
    assert segment.nominal_minutes == 8
    assert segment.valid_minutes == 8
    assert segment.unproven_minutes == 0
    assert len(segment.corroborated_runs) == 1
    assert segment.corroborated_runs[0].minutes == 8

    assert report.monthly_independent_wait_counts == {"2026-03": 1}
    assert report.monthly_valid_minutes == {"2026-03": 8}


def test_cross_day_wait_without_credential_is_split_and_marked_unprovable():
    report = build_queue_report(cross_day_events(with_credential=False))

    assert report.daily_valid_minutes == {
        date(2026, 3, 10): 1,
        date(2026, 3, 11): 1,
    }
    assert report.longest_corroborated_wait.minutes == 1
    assert len(report.unprovable_intervals) == 1

    gap = report.unprovable_intervals[0]
    assert gap.request_id == "REQ-1"
    assert gap.segment_no == 1
    assert gap.start == dt("2026-03-10 23:59")
    assert gap.end == dt("2026-03-11 00:05")
    assert gap.minutes == 6

    segment = report.segments[0]
    assert segment.valid_minutes == 2
    assert segment.unproven_minutes == 6
    assert len(segment.corroborated_runs) == 2


def test_cross_month_wait_attributes_minutes_to_each_day_and_count_to_start_month():
    events = [
        {
            "request_id": "MONTH-1",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-01-31 23:58"),
        },
        {
            "request_id": "MONTH-1",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-02-01 00:06"),
        },
        {
            "request_id": "MONTH-1",
            "segment_no": 1,
            "type": "duration_evidence",
            "start": dt("2026-01-31 23:58"),
            "end": dt("2026-02-01 00:06"),
        },
    ]

    report = build_queue_report(events)

    assert report.daily_valid_minutes == {
        date(2026, 1, 31): 2,
        date(2026, 2, 1): 6,
    }
    assert report.monthly_independent_wait_counts == {"2026-01": 1}
    assert report.monthly_valid_minutes == {"2026-01": 2, "2026-02": 6}
    assert report.monthly_longest_corroborated == {"2026-01": 8}
    assert report.monthly_report("2026-01").independent_wait_count == 1
    assert report.monthly_report("2026-02").independent_wait_count == 0


def test_legal_reopen_after_genuine_completion_is_independent_segment():
    events = [
        {
            "request_id": "REOPEN-1",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-03-13 09:00"),
        },
        {
            "request_id": "REOPEN-1",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-03-13 09:10"),
        },
        {
            "request_id": "REOPEN-1",
            "segment_no": 2,
            "type": "reopen",
            "timestamp": dt("2026-03-13 09:20"),
        },
        {
            "request_id": "REOPEN-1",
            "segment_no": 2,
            "type": "complete",
            "timestamp": dt("2026-03-13 09:30"),
        },
    ]

    report = build_queue_report(events)

    assert [segment.segment_no for segment in report.segments] == [1, 2]
    assert report.monthly_independent_wait_counts == {"2026-03": 2}
    assert report.daily_report(date(2026, 3, 13)).wait_count == 2


def test_reopen_without_prior_completion_does_not_add_count():
    events = [
        {
            "request_id": "REOPEN-2",
            "type": "start",
            "timestamp": dt("2026-03-13 10:00"),
        },
        {
            "request_id": "REOPEN-2",
            "type": "reopen",
            "timestamp": dt("2026-03-13 10:05"),
        },
        {
            "request_id": "REOPEN-2",
            "type": "complete",
            "timestamp": dt("2026-03-13 10:20"),
        },
    ]

    report = build_queue_report(events)

    assert len(report.segments) == 1
    assert report.monthly_independent_wait_counts == {"2026-03": 1}


def test_confirmed_downtime_excluded_and_breaks_longest_wait():
    events = [
        {
            "request_id": "DOWN-1",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-03-12 10:00"),
        },
        {
            "request_id": "DOWN-1",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-03-12 12:00"),
        },
        {
            "request_id": "DOWN-1",
            "segment_no": 1,
            "type": "duration_evidence",
            "start": dt("2026-03-12 10:00"),
            "end": dt("2026-03-12 12:00"),
        },
        {
            "request_id": "DOWN-1",
            "segment_no": 1,
            "type": "downtime",
            "start": dt("2026-03-12 10:30"),
            "end": dt("2026-03-12 11:00"),
        },
    ]

    report = build_queue_report(events)
    segment = report.segments[0]

    assert segment.valid_minutes == 90
    assert segment.downtime_minutes == 30
    assert segment.unproven_minutes == 0
    assert [run.minutes for run in segment.corroborated_runs] == [30, 60]
    assert report.longest_corroborated_wait.minutes == 60
    assert report.daily_valid_minutes == {date(2026, 3, 12): 90}
    assert report.daily_downtime_minutes == {date(2026, 3, 12): 30}
    assert report.unprovable_intervals == []


def test_display_id_reuse_on_different_days_keeps_request_identity():
    events = [
        {
            "request_id": "REQ-A",
            "segment_no": 1,
            "display_id": "D-7",
            "type": "start",
            "timestamp": dt("2026-01-05 10:00"),
        },
        {
            "request_id": "REQ-A",
            "segment_no": 1,
            "display_id": "D-7",
            "type": "complete",
            "timestamp": dt("2026-01-05 10:05"),
        },
        {
            "request_id": "REQ-B",
            "segment_no": 1,
            "display_id": "D-7",
            "type": "start",
            "timestamp": dt("2026-01-06 11:00"),
        },
        {
            "request_id": "REQ-B",
            "segment_no": 1,
            "display_id": "D-7",
            "type": "complete",
            "timestamp": dt("2026-01-06 11:04"),
        },
    ]

    report = build_queue_report(events)

    assert {segment.request_id for segment in report.segments} == {"REQ-A", "REQ-B"}
    assert len(report.segments) == 2
    assert report.monthly_independent_wait_counts == {"2026-01": 2}
    assert report.daily_report(date(2026, 1, 5)).wait_count == 1
    assert report.daily_report(date(2026, 1, 6)).wait_count == 1

    details = {(detail.day, detail.request_id) for detail in report.day_details}
    assert (date(2026, 1, 5), "REQ-A") in details
    assert (date(2026, 1, 6), "REQ-B") in details


def _mixed_dataset():
    return [
        {
            "request_id": "R1",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-04-01 09:00"),
        },
        {
            "request_id": "R1",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-04-01 09:10"),
        },
        {
            "request_id": "R1",
            "segment_no": 1,
            "type": "duration_evidence",
            "start": dt("2026-04-01 09:00"),
            "end": dt("2026-04-01 09:10"),
        },
        {
            "request_id": "R2",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-04-01 10:00"),
        },
        {
            "request_id": "R2",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-04-01 10:30"),
        },
        {
            "request_id": "R2",
            "segment_no": 1,
            "type": "duration_evidence",
            "start": dt("2026-04-01 10:00"),
            "end": dt("2026-04-01 10:30"),
        },
        {
            "request_id": "R2",
            "segment_no": 1,
            "type": "downtime",
            "start": dt("2026-04-01 10:10"),
            "end": dt("2026-04-01 10:20"),
        },
        {
            "request_id": "R3",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-04-01 11:00"),
        },
        {
            "request_id": "R3",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-04-01 11:05"),
        },
    ]


def test_headline_provides_all_four_required_outputs():
    report = build_queue_report(_mixed_dataset())
    headline = report.headline()

    assert set(headline) == {
        "daily_valid_minutes",
        "monthly_independent_wait_count",
        "longest_corroborated_wait",
        "unprovable_intervals",
    }
    assert headline["daily_valid_minutes"] == {"2026-04-01": 32}
    assert headline["monthly_independent_wait_count"] == {"2026-04": 3}
    assert headline["longest_corroborated_wait"]["minutes"] == 10
    assert headline["longest_corroborated_wait"]["request_id"] == "R1"
    assert len(headline["unprovable_intervals"]) == 1
    assert headline["unprovable_intervals"][0]["request_id"] == "R3"
    assert headline["unprovable_intervals"][0]["minutes"] == 3

    serialized = json.loads(report.to_json())
    assert serialized["daily_valid_minutes"] == {"2026-04-01": 32}
    assert serialized["monthly_independent_wait_counts"] == {"2026-04": 3}


def test_shard_size_and_completion_order_do_not_change_result():
    events = _mixed_dataset() + cross_day_events(with_credential=True)

    canonical = QueueReportBuilder(events).build().to_dict()

    fixed = QueueReportBuilder()
    for index in range(0, len(events), 3):
        fixed.add_shard(events[index : index + 3], f"shard-{index // 3}")
    assert fixed.build().to_dict() == canonical

    rng = random.Random(62994)
    shuffled = events[:]
    rng.shuffle(shuffled)
    variable = QueueReportBuilder()
    sizes = [1, 5, 2, 4, 2, 3]
    cursor = 0
    shard_index = 0
    while cursor < len(shuffled):
        size = sizes[shard_index % len(sizes)]
        variable.add_shard(shuffled[cursor : cursor + size], f"vary-{shard_index}")
        cursor += size
        shard_index += 1
    assert variable.build().to_dict() == canonical

    reversed_shards = QueueReportBuilder().add_shard(list(reversed(events)), "reversed")
    assert reversed_shards.build().to_dict() == canonical


def test_overlapping_and_duplicate_shards_are_idempotent():
    events = _mixed_dataset()
    builder = QueueReportBuilder()
    for _ in range(2):
        builder.add_shard(events[:5], "first-half")
        builder.add_shard(events[5:], "second-half")

    assert builder.build().to_dict() == QueueReportBuilder(events).build().to_dict()


def test_iso_strings_epoch_and_chinese_aliases_are_accepted():
    iso_events = [
        {"request_id": "ISO-1", "type": "start", "timestamp": "2026-05-01T09:00:00"},
        {"request_id": "ISO-1", "type": "complete", "timestamp": "2026-05-01T09:03:00"},
        {
            "request_id": "ISO-1",
            "type": "duration_evidence",
            "start": "2026-05-01T09:00:00",
            "end": "2026-05-01T09:03:00",
        },
    ]
    report = build_queue_report(iso_events)
    assert report.daily_valid_minutes == {date(2026, 5, 1): 3}
    assert report.longest_corroborated_wait.minutes == 3

    chinese_events = [
        {
            "请求号": "CN-1",
            "办理段号": 1,
            "类型": "开始",
            "时间": "2026-05-02 08:00:00",
        },
        {
            "请求号": "CN-1",
            "办理段号": 1,
            "类型": "真实完结",
            "时间": "2026-05-02 08:04:00",
        },
        {
            "请求号": "CN-1",
            "办理段号": 1,
            "类型": "真实持续凭据",
            "开始": "2026-05-02 08:00:00",
            "结束": "2026-05-02 08:04:00",
        },
    ]
    report_cn = build_queue_report(chinese_events)
    assert report_cn.monthly_independent_wait_counts == {"2026-05": 1}
    assert report_cn.longest_corroborated_wait.minutes == 4

    epoch_event = parse_event(
        {"request_id": "EP-1", "type": "start", "timestamp": 1777622400}
    )
    assert epoch_event.request_id == "EP-1"


def test_missing_request_identity_raises():
    with pytest.raises(ValueError, match="request id"):
        build_queue_report([{"type": "start", "timestamp": dt("2026-03-10 09:00")}])


def test_top_level_joblib_exports():
    assert joblib.build_queue_report is build_queue_report
    assert joblib.QueueReport is not None
    assert joblib.QueueReportBuilder is QueueReportBuilder
    assert joblib.QueueReportStore is QueueReportStore


def _two_month_store_dataset():
    return [
        {
            "request_id": "JAN-1",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-01-05 10:00"),
        },
        {
            "request_id": "JAN-1",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-01-05 10:05"),
        },
        {
            "request_id": "JAN-2",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-01-06 11:00"),
        },
        {
            "request_id": "JAN-2",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-01-06 11:04"),
        },
        {
            "request_id": "FEB-1",
            "segment_no": 1,
            "type": "start",
            "timestamp": dt("2026-02-01 09:00"),
        },
        {
            "request_id": "FEB-1",
            "segment_no": 1,
            "type": "complete",
            "timestamp": dt("2026-02-01 12:00"),
        },
        {
            "request_id": "FEB-1",
            "segment_no": 1,
            "type": "downtime",
            "start": dt("2026-02-01 10:30"),
            "end": dt("2026-02-01 11:00"),
        },
    ]


def test_local_supplement_only_changes_associated_request_month():
    store = QueueReportStore()
    assert store.ingest(_two_month_store_dataset()[:4]) == ["JAN-1", "JAN-2"]
    assert store.ingest(_two_month_store_dataset()[4:]) == ["FEB-1"]

    jan_issued = store.issue_month("2026-01").to_dict()
    feb_issued = store.issue_month("2026-02").to_dict()
    feb_snapshot_before = store.monthly_report("2026-02", issued=True).to_dict()

    supplemented = store.supplement(
        "JAN-1",
        [
            {
                "request_id": "JAN-1",
                "segment_no": 1,
                "type": "duration_evidence",
                "start": dt("2026-01-05 10:00"),
                "end": dt("2026-01-05 10:05"),
            }
        ],
    )

    assert supplemented.month == "2026-01"
    jan_one = next(
        segment
        for segment in store.snapshot().segments
        if segment.request_id == "JAN-1"
    )
    assert jan_one.valid_minutes == 5
    assert jan_one.longest_corroborated_minutes == 5

    assert store.monthly_report("2026-02", issued=True).to_dict() == feb_snapshot_before
    assert store.monthly_report("2026-02").to_dict() == feb_issued
    assert store.monthly_report("2026-01").to_dict() != jan_issued
    assert store.monthly_report("2026-01", issued=True).to_dict() == jan_issued


def test_old_day_with_missing_range_can_be_reopened_and_backfilled():
    store = QueueReportStore()
    store.ingest(
        [
            {
                "request_id": "BACKFILL-1",
                "segment_no": 1,
                "type": "start",
                "timestamp": dt("2026-01-06 11:00"),
            },
            {
                "request_id": "BACKFILL-1",
                "segment_no": 1,
                "type": "complete",
                "timestamp": dt("2026-01-06 11:04"),
            },
        ]
    )

    day = date(2026, 1, 6)
    assert store.daily_report(day).unproven_minutes == 2

    reopened = store.reopen_day(day)
    assert reopened.status == "reopened"

    store.supplement(
        "BACKFILL-1",
        [
            {
                "request_id": "BACKFILL-1",
                "segment_no": 1,
                "type": "duration_evidence",
                "start": dt("2026-01-06 11:00"),
                "end": dt("2026-01-06 11:04"),
            }
        ],
    )

    day_report = store.daily_report(day)
    assert day_report.unproven_minutes == 0
    assert day_report.valid_minutes == 4
    assert day_report.status == "reopened"
