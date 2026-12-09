"""Tests for evidence-based Counter reconciliation (GSB1109-PERSONAL-62979).

The scenario mirrors the task brief: a station's old generation reports
100 -> 110 (growth 10), its restarted new generation reports 3 -> 8 -> 12 with
the last interval much longer (provable growth 5, tail delta 4 pending), and
an independent line keeps reporting normally. Duplicate deliveries,
out-of-order arrivals, same-generation backfills, sealed-window receipts and
bounded streaming memory are all exercised against the public API.
"""

import json
import random
import subprocess
import sys

import pytest

from prometheus_client.counter_reconcile import (
    ContinuityPolicy,
    DailyReportLedger,
    Reading,
    StreamingReconciler,
    reconcile,
    stream_reconcile,
    validate_backfill,
)

BASE_TIME = 1_000_000.0
CADENCE = 60.0
GAP_POLICY = ContinuityPolicy(max_gap=CADENCE * 1.25)


def at(offset):
    return BASE_TIME + offset


def canonical_readings():
    """The exact evidence set from the brief, with ASCII identifiers."""
    readings = [
        Reading("station-a", 100.0, at(0), line="line-1", generation="old", record_id="old-1"),
        Reading("station-a", 110.0, at(60), line="line-1", generation="old", record_id="old-2"),
        Reading("station-a", 3.0, at(120), line="line-1", generation="new", record_id="new-1"),
        Reading("station-a", 8.0, at(180), line="line-1", generation="new", record_id="new-2"),
        Reading("station-a", 12.0, at(300), line="line-1", generation="new", record_id="new-3"),
    ]
    for index in range(6):
        readings.append(
            Reading(
                "station-b",
                1000.0 + 10.0 * index,
                at(60 * index),
                line="line-2",
                generation="steady",
                record_id=f"b-{index}",
            )
        )
    return readings


def test_canonical_station_growth_coverage_gap_and_pending_tail():
    report = reconcile(canonical_readings())
    station_a = report.station("station-a", "line-1")

    assert station_a is not None
    assert station_a.confirmed_growth == pytest.approx(15.0)
    assert station_a.pending_growth == pytest.approx(4.0)
    assert station_a.observed_growth == pytest.approx(19.0)
    assert station_a.status == "pending"
    assert station_a.sample_count == 5

    old = station_a.generation("old")
    assert old is not None
    assert old.confirmed_growth == pytest.approx(10.0)
    assert old.pending_growth == 0
    assert len(old.segments) == 1
    old_segment = old.segments[0]
    assert old_segment.start_value == 100.0
    assert old_segment.end_value == 110.0
    assert old_segment.growth == pytest.approx(10.0)
    assert old_segment.sample_count == 2
    assert old_segment.duration == pytest.approx(60.0)
    assert old_segment.start_time == at(0)
    assert old_segment.end_time == at(60)

    new = station_a.generation("new")
    assert new is not None
    assert new.confirmed_growth == pytest.approx(5.0)
    assert new.pending_growth == pytest.approx(4.0)
    assert len(new.gaps) == 1
    tail_gap = new.gaps[0]
    assert tail_gap.start_time == at(180)
    assert tail_gap.end_time == at(300)
    assert tail_gap.duration == pytest.approx(120.0)
    assert tail_gap.start_value == 8.0
    assert tail_gap.end_value == 12.0
    assert tail_gap.observed_delta == pytest.approx(4.0)
    assert tail_gap.status == "pending"
    assert tail_gap.bridged is False

    continuous_segments = [segment for segment in new.segments if segment.kind == "continuous"]
    assert len(continuous_segments) == 1
    assert continuous_segments[0].growth == pytest.approx(5.0)
    assert continuous_segments[0].start_time == at(120)
    assert continuous_segments[0].end_time == at(180)
    assert any(segment.kind == "point" and segment.end_value == 12.0 for segment in new.segments)

    assert station_a.coverage_start == at(0)
    assert station_a.coverage_end == at(300)
    assert station_a.gap_duration == pytest.approx(120.0)
    assert station_a.covered_duration == pytest.approx(120.0)
    assert station_a.reset_boundary_duration == pytest.approx(60.0)


def test_restart_is_a_generation_boundary_not_zero_speed():
    report = reconcile(canonical_readings())
    station_a = report.station("station-a", "line-1")
    assert len(station_a.reset_events) == 1
    reset = station_a.reset_events[0]
    assert reset.at_time == at(120)
    assert reset.from_generation == "old"
    assert reset.to_generation == "new"
    assert reset.from_value == 110.0
    assert reset.to_value == 3.0
    assert "counter_decrease" in reset.reason
    assert "explicit_generation" in reset.reason
    assert station_a.effective_zeros == ()
    assert not any(zero.value == 0 for zero in station_a.effective_zeros)


def test_reset_detected_without_explicit_generation_labels():
    readings = [
        Reading("s", 100.0, at(0)),
        Reading("s", 110.0, at(60)),
        Reading("s", 3.0, at(120)),
        Reading("s", 8.0, at(180)),
        Reading("s", 12.0, at(300)),
    ]
    report = reconcile(readings)
    station = report.station("s")
    assert station is not None
    assert station.confirmed_growth == pytest.approx(15.0)
    assert station.pending_growth == pytest.approx(4.0)
    assert len(station.reset_events) == 1
    assert station.reset_events[0].reason == "counter_decrease"
    assert len(station.generations) == 2


def test_independent_line_keeps_normal_accounting_and_is_isolated():
    report = reconcile(canonical_readings())
    station_b = report.station("station-b", "line-2")
    assert station_b is not None
    assert station_b.confirmed_growth == pytest.approx(50.0)
    assert station_b.pending_growth == 0
    assert station_b.gaps == ()
    assert station_b.reset_events == ()
    assert len(station_b.generations) == 1
    segment = station_b.generations[0].segments[0]
    assert segment.growth == pytest.approx(50.0)
    assert segment.sample_count == 6
    assert segment.duration == pytest.approx(300.0)

    report_without_a = reconcile(
        [reading for reading in canonical_readings() if reading.station == "station-b"]
    )
    assert report_without_a.station("station-b", "line-2").to_dict() == station_b.to_dict()


def test_effective_zero_merges_adjacent_flat_pairs():
    flat = reconcile(
        [
            Reading("z", 5.0, 0.0, generation="g"),
            Reading("z", 5.0, 60.0, generation="g"),
            Reading("z", 5.0, 120.0, generation="g"),
        ],
        GAP_POLICY,
    )
    station = flat.station("z")
    assert station.confirmed_growth == 0
    assert len(station.effective_zeros) == 1
    zero = station.effective_zeros[0]
    assert (zero.start_time, zero.end_time, zero.value, zero.pair_count) == (
        0.0,
        120.0,
        5.0,
        2,
    )

    mixed = reconcile(
        [
            Reading("z2", 7.0, 0.0, generation="g"),
            Reading("z2", 7.0, 60.0, generation="g"),
            Reading("z2", 9.0, 120.0, generation="g"),
        ],
        GAP_POLICY,
    )
    mixed_station = mixed.station("z2")
    assert mixed_station.confirmed_growth == pytest.approx(2.0)
    assert len(mixed_station.effective_zeros) == 1
    assert mixed_station.effective_zeros[0].pair_count == 1
    assert mixed_station.effective_zeros[0].start_time == 0.0
    assert mixed_station.effective_zeros[0].end_time == 60.0


def test_flat_long_gap_is_not_an_effective_zero():
    report = reconcile(
        [Reading("d", 1.0, 0.0, generation="g"), Reading("d", 1.0, 300.0, generation="g")],
        ContinuityPolicy(max_gap=60.0),
    )
    station = report.station("d")
    assert station.effective_zeros == ()
    assert len(station.gaps) == 1
    assert station.gaps[0].observed_delta == 0
    assert station.gaps[0].status == "pending"
    assert station.pending_growth == 0


def test_duplicate_record_id_and_identical_content_are_counted_once():
    readings = canonical_readings()
    duplicated = readings + [
        Reading(
            "station-a",
            8.0,
            at(180),
            line="line-1",
            generation="new",
            record_id="new-2",
        ),
        Reading(
            "station-a",
            110.0,
            at(60),
            line="line-1",
            generation="old",
            record_id="different-delivery-id",
        ),
    ]
    report = reconcile(duplicated)
    assert report.duplicate_records == 2
    assert "new-2" in report.duplicate_record_ids
    station_a = report.station("station-a", "line-1")
    assert station_a.confirmed_growth == pytest.approx(15.0)
    assert station_a.pending_growth == pytest.approx(4.0)
    assert station_a.sample_count == 5


def test_shuffled_arrival_order_produces_same_evidence_accounting():
    ordered = reconcile(canonical_readings())
    shuffled_data = canonical_readings()
    random.Random(62979).shuffle(shuffled_data)
    shuffled = reconcile(shuffled_data)

    def canonical_stations(report):
        return sorted(
            report.to_dict()["stations"],
            key=lambda station: (station["station"], station["line"] or ""),
        )

    assert canonical_stations(shuffled) == canonical_stations(ordered)
    assert shuffled.duplicate_records == ordered.duplicate_records
    assert json.dumps(
        canonical_stations(shuffled), sort_keys=True, ensure_ascii=False
    ) == json.dumps(
        canonical_stations(ordered), sort_keys=True, ensure_ascii=False
    )


def test_valid_same_generation_backfill_confirms_tail_four():
    initial = reconcile(canonical_readings())
    tail_gap = initial.station("station-a", "line-1").gaps[0]
    backfill = Reading(
        "station-a",
        10.0,
        at(240),
        line="line-1",
        generation="new",
        record_id="new-backfill-1",
    )
    valid, reason = validate_backfill(tail_gap, backfill)
    assert valid is True
    assert "same-generation" in reason

    revised = reconcile(canonical_readings() + [backfill])
    station_a = revised.station("station-a", "line-1")
    assert station_a.pending_growth == 0
    assert station_a.confirmed_growth == pytest.approx(19.0)
    assert station_a.gaps == ()
    new_generation = station_a.generation("new")
    assert new_generation.confirmed_growth == pytest.approx(9.0)
    assert len(new_generation.segments) == 1
    segment = new_generation.segments[0]
    assert segment.start_value == 3.0
    assert segment.end_value == 12.0
    assert segment.growth == pytest.approx(9.0)
    assert segment.sample_count == 4
    assert segment.duration == pytest.approx(180.0)

    old = station_a.generation("old")
    assert old.confirmed_growth == pytest.approx(10.0)
    independent = revised.station("station-b", "line-2")
    assert independent.confirmed_growth == pytest.approx(50.0)


@pytest.mark.parametrize(
    "backfill_kwargs",
    [
        dict(station="station-a", value=10.0, offset=240, line="line-1", generation="old"),
        dict(station="station-b", value=10.0, offset=240, line="line-2", generation="new"),
        dict(station="station-a", value=13.0, offset=240, line="line-1", generation="new"),
        dict(station="station-a", value=7.0, offset=240, line="line-1", generation="new"),
        dict(station="station-a", value=10.0, offset=180, line="line-1", generation="new"),
        dict(station="station-a", value=10.0, offset=300, line="line-1", generation="new"),
    ],
)
def test_invalid_backfills_are_rejected(backfill_kwargs):
    initial = reconcile(canonical_readings())
    tail_gap = initial.station("station-a", "line-1").gaps[0]
    backfill = Reading(
        **{
            key: (at(value) if key == "offset" else value)
            for key, value in backfill_kwargs.items()
            if key != "offset"
        },
        timestamp=at(backfill_kwargs["offset"]),
        record_id="bad-backfill",
    )
    valid, reason = validate_backfill(tail_gap, backfill)
    assert valid is False
    assert reason


def test_wrong_generation_backfill_leaves_tail_pending():
    wrong_generation = Reading(
        "station-a", 10.0, at(240), line="line-1", generation="old", record_id="bf-old"
    )
    report = reconcile(canonical_readings() + [wrong_generation])
    station_a = report.station("station-a", "line-1")
    assert station_a.pending_growth == pytest.approx(4.0)
    assert station_a.confirmed_growth == pytest.approx(15.0)


def test_ledger_ingest_receipt_dedup_and_readable_after_seal():
    ledger = DailyReportLedger(window_seconds=10**9, clock=lambda: 1234.0)
    batch = ledger.ingest(canonical_readings(), batch_id="initial-batch")
    assert batch.batch_id == "initial-batch"
    assert batch.received == 11
    assert batch.accepted == 11
    assert batch.duplicates == 0
    assert batch.rejected == 0
    assert batch.created_at == 1234.0
    assert ledger.get_receipt("initial-batch") is batch

    duplicate_batch = ledger.ingest([canonical_readings()[3]], batch_id="duplicate-batch")
    assert duplicate_batch.duplicates == 1
    assert duplicate_batch.accepted == 0
    assert duplicate_batch.items[0].status == "duplicate"
    assert ledger.get_receipt("duplicate-batch") is duplicate_batch

    window_id = ledger.window_id_for(at(0))
    assert window_id == "0"
    snapshot = ledger.seal_window(window_id)
    assert snapshot.version == 0
    assert ledger.is_sealed(window_id)

    assert ledger.get_receipt("initial-batch") is batch
    assert "initial-batch" in [receipt.batch_id for receipt in ledger.receipts_for_window(window_id)]
    assert "duplicate-batch" in [
        receipt.batch_id for receipt in ledger.receipts_for_window(window_id)
    ]

    frozen_a = snapshot.report.station("station-a", "line-1")
    assert frozen_a.confirmed_growth == pytest.approx(15.0)
    assert frozen_a.pending_growth == pytest.approx(4.0)


def test_sealed_window_backfill_creates_revision_but_keeps_original_snapshot():
    ledger = DailyReportLedger(window_seconds=10**9)
    ledger.ingest(canonical_readings(), batch_id="initial-batch")
    window_id = ledger.window_id_for(at(0))
    snapshot = ledger.seal_window(window_id)

    backfill = Reading(
        "station-a", 10.0, at(240), line="line-1", generation="new", record_id="bf-1"
    )
    backfill_receipt = ledger.ingest([backfill], batch_id="backfill-batch")
    assert backfill_receipt.accepted == 1
    assert backfill_receipt.late_backfills == 1
    assert backfill_receipt.items[0].status == "late_backfill"

    revision = ledger.latest_revision(window_id)
    assert revision is not None
    assert revision.version == 1
    assert revision.batch_id == "backfill-batch"
    assert len(revision.resolved_gaps) == 1
    resolved = revision.resolved_gaps[0]
    assert resolved.station == "station-a"
    assert resolved.generation == "new"
    assert resolved.start_time == at(180)
    assert resolved.end_time == at(300)
    assert resolved.confirmed_delta == pytest.approx(4.0)
    assert resolved.filling_record_ids == ("bf-1",)

    revised_a = revision.report.station("station-a", "line-1")
    assert revised_a.confirmed_growth == pytest.approx(19.0)
    assert revised_a.pending_growth == 0
    revised_b = revision.report.station("station-b", "line-2")
    assert revised_b.confirmed_growth == pytest.approx(50.0)

    frozen_a = snapshot.report.station("station-a", "line-1")
    assert frozen_a.confirmed_growth == pytest.approx(15.0)
    assert frozen_a.pending_growth == pytest.approx(4.0)
    frozen_b = snapshot.report.station("station-b", "line-2")
    assert frozen_b.confirmed_growth == pytest.approx(50.0)

    current = ledger.current_report(window_id)
    assert current.station("station-a", "line-1").confirmed_growth == pytest.approx(19.0)
    assert ledger.snapshot(window_id) is snapshot


def test_invalid_record_is_rejected_without_poisoning_ledger():
    ledger = DailyReportLedger(window_seconds=10**9)
    receipt = ledger.ingest(
        [
            canonical_readings()[0],
            {"station": "bad", "value": "not-a-number", "timestamp": at(10)},
            {"station": "", "value": 1, "timestamp": at(10)},
        ],
        batch_id="mixed-batch",
    )
    assert receipt.received == 3
    assert receipt.accepted == 1
    assert receipt.rejected == 2
    assert all(item.status == "rejected" for item in receipt.items if item.status == "rejected")
    report = ledger.report()
    assert report.station("station-a", "line-1").confirmed_growth == 0.0


def test_dict_chinese_keys_and_tuple_coercion():
    reading = Reading.coerce(
        {"站": "甲", "产线": "一号", "代": "old", "时间戳": 1000.0, "值": "100", "收件id": "x1"}
    )
    assert reading.station == "甲"
    assert reading.line == "一号"
    assert reading.generation == "old"
    assert reading.timestamp == 1000.0
    assert reading.value == 100.0
    assert reading.record_id == "x1"

    assert Reading.coerce(("s", 3, 1.0)).value == 3.0
    assert Reading.coerce(("s", "l", 3, 1.0)).line == "l"

    report = reconcile(
        [
            {"station": "s", "value": 100, "timestamp": 0, "generation": "g"},
            {"station": "s", "value": 110, "timestamp": 60, "generation": "g"},
        ],
        GAP_POLICY,
    )
    assert report.station("s").confirmed_growth == 10.0

    with pytest.raises(ValueError):
        Reading.coerce({"station": "s", "value": 1})
    with pytest.raises(ValueError):
        Reading("s", float("nan"), 0.0)


def test_json_and_text_serialization():
    report = reconcile(canonical_readings())
    encoded = report.to_json()
    decoded = json.loads(encoded)
    assert decoded["stations"][0]["station"] in {"station-a", "station-b"}
    assert json.dumps(report.to_dict(), ensure_ascii=False)

    receipt = DailyReportLedger().ingest(canonical_readings()[:2], batch_id="b")
    assert json.loads(json.dumps(receipt.to_dict(), ensure_ascii=False))["batch_id"] == "b"

    text = report.render_text()
    assert "Counter reconciliation report" in text
    assert "GAP" in text
    assert "pending_growth=4" in text
    zero_report = reconcile(
        [Reading("z", 1, 0, generation="g"), Reading("z", 1, 60, generation="g")],
        GAP_POLICY,
    )
    assert "EFFECTIVE_ZERO" in zero_report.render_text()


def test_streaming_reconciler_matches_batch_and_keeps_bounded_state():
    records = canonical_readings()
    batch_report = reconcile(records, ContinuityPolicy(max_gap=75.0))
    stream = StreamingReconciler(ContinuityPolicy(max_gap=75.0))
    stream_report = stream.feed(iter(records)).report()

    batch_a = batch_report.station("station-a", "line-1")
    stream_a = stream_report.station("station-a", "line-1")
    assert stream_a.confirmed_growth == batch_a.confirmed_growth
    assert stream_a.pending_growth == batch_a.pending_growth
    assert stream_a.confirmed_growth == pytest.approx(15.0)
    assert stream_a.pending_growth == pytest.approx(4.0)
    stream_b = stream_report.station("station-b", "line-2")
    assert stream_b.confirmed_growth == pytest.approx(50.0)
    assert stream.retained_record_count() <= 6

    convenience = stream_reconcile(
        [Reading("c", index, index * 60.0, generation="g") for index in range(100)],
        ContinuityPolicy(max_gap=60.0),
    )
    assert convenience.station("c").confirmed_growth == pytest.approx(99.0)


def test_long_scroll_state_does_not_grow_with_history():
    total = 200_000

    def scroll():
        for index in range(total):
            yield Reading(
                "long-scroll-station",
                float(index),
                float(index * 60),
                generation="scroll-gen",
                record_id=f"scroll-{index}",
            )

    stream = StreamingReconciler(ContinuityPolicy(max_gap=60.0))
    report = stream.feed(scroll()).report()
    station = report.station("long-scroll-station")
    assert station.confirmed_growth == pytest.approx(total - 1)
    assert station.pending_growth == 0
    assert len(station.generations[0].segments) == 1
    assert stream.retained_record_count() == 1


def test_demo_cli_outputs_required_accounting(capsys):
    from prometheus_client.counter_reconcile import main

    exit_code = main(["demo", "--stress", "64"])
    assert exit_code == 0
    output = capsys.readouterr().out
    assert "confirmed_growth=15" in output
    assert "pending_growth=4" in output
    assert "A站已证合计=19" in output
    assert "revision=1" in output
    assert "duplicate-batch" in output
    assert "late_backfill" in output
    assert "增长=63 (预期 63)" in output
    assert "保留区间记录数=1" in output


def test_module_as_main_subprocess():
    result = subprocess.run(
        [sys.executable, "-m", "prometheus_client.counter_reconcile", "demo", "--stress", "16"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "旧代实际增长 10" in result.stdout
    assert "尾段 4 待核" in result.stdout
