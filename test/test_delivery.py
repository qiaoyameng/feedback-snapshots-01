import pytest

import msgpack
from msgpack.delivery import (
    CapacityError,
    DeliveryEngine,
    MalformedEvent,
    ResumeMismatch,
    compute_batch_digest,
)


def pack(event):
    return msgpack.packb(event, use_bin_type=True)


def event_dict(device, batch, version, fields):
    return {"type": "dict", "device": device, "batch": batch, "version": version, "fields": fields}


def event_row(device, batch, row, values, version=None, columns=None):
    event = {"type": "row", "device": device, "batch": batch, "row": row, "values": values}
    if version is not None:
        event["dict"] = version
    if columns is not None:
        event["columns"] = columns
    return event


def event_seal(device, batch, rows, digest=None):
    event = {"type": "seal", "device": device, "batch": batch, "rows": rows}
    if digest is not None:
        event["digest"] = digest
    return event


def drive(engine, events, chunk=None):
    data = b"".join(pack(event) for event in events)
    if chunk is None:
        engine.feed(data)
    else:
        for index in range(0, len(data), chunk):
            engine.feed(data[index : index + chunk])
    return engine.process()


def test_simple_batch_confirms():
    engine = DeliveryEngine()
    processed = drive(
        engine,
        [
            event_dict("a", "b1", 1, ["x", "y"]),
            event_row("a", "b1", 0, [1, 2], version=1),
            event_row("a", "b1", 1, [3, 4], version=1),
            event_seal("a", "b1", 2),
        ],
    )
    receipt = engine.receipts[("a", "b1")]
    assert [row.row for row in receipt.rows] == [0, 1]
    assert receipt.rows[0].columns == ("x", "y")
    assert processed[-1].confirmations == (receipt,)
    assert receipt.start == 0
    assert receipt.end == processed[-1].end


def test_sealed_later_row_confirms_without_early_rows():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b1", 1, ["x"]),
            event_seal("a", "b1", 2),
            event_row("a", "b1", 1, [9], version=1),
            event_row("a", "b1", 0, [8], version=1),
        ],
    )
    receipt = engine.receipts[("a", "b1")]
    assert len(receipt.rows) == 2
    status = engine.status("a", "b1")
    assert status.confirmed


def test_independent_batch_confirms_while_old_batch_pending():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "old", 1, ["x", "y"]),
            event_row("a", "old", 1, [1, 2], version=1),
            event_dict("a", "small", 1, ["x"]),
            event_row("a", "small", 0, [7], version=1),
            event_seal("a", "small", 1),
        ],
    )
    assert "small" in {batch for device, batch in engine.receipts}
    old = engine.status("a", "old")
    assert not old.confirmed and not old.sealed
    assert old.highest_row == 1
    assert old.missing_ranges == ((0, 0),)
    assert old.unresolved_rows == ()


def test_same_dict_version_in_other_batch_does_not_leak_columns():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "one", 7, ["amount"]),
            event_dict("a", "two", 7, ["order_id", "amount"]),
            event_row("a", "one", 0, [1], version=7),
            event_row("a", "two", 0, [99, 2], version=7),
        ],
    )
    assert engine.status("a", "one").unresolved_rows == ()
    assert engine.status("a", "two").unresolved_rows == ()
    one = engine.status("a", "one")
    two = engine.status("a", "two")
    # batch two has two columns and must not use batch one's single column
    assert one.rows_received == 1 and two.rows_received == 1
    drive(engine, [event_seal("a", "one", 1), event_seal("a", "two", 1)])
    assert engine.receipts[("a", "one")].rows[0].columns == ("amount",)
    assert engine.receipts[("a", "two")].rows[0].columns == ("order_id", "amount")


def test_changed_resend_is_conflict_not_duplicate_and_blocks_confirmation():
    engine = DeliveryEngine()
    events = drive(
        engine,
        [
            event_dict("a", "b", 1, ["x"]),
            event_row("a", "b", 0, [10], version=1),
            event_row("a", "b", 0, [11], version=1),
            event_seal("a", "b", 1),
        ],
    )
    kinds = [anomaly.kind for anomaly in engine.anomalies]
    assert "conflict" in kinds
    assert "duplicate" not in kinds
    assert ("a", "b") not in engine.receipts
    assert engine.status("a", "b").conflicts == (0,)
    assert events[2].confirmations == ()


def test_same_value_in_different_physical_encoding_is_duplicate_with_variants():
    engine = DeliveryEngine()
    engine.feed(pack(event_dict("a", "b", 1, ["x"])))
    value_a = msgpack.packb(
        {"type": "row", "device": "a", "batch": "b", "row": 0, "dict": 1, "values": [1]}
    )
    value_b = msgpack.packb(
        {"type": "row", "device": "a", "batch": "b", "dict": 1, "values": [1], "row": 0},
        use_bin_type=True,
    )
    assert value_a != value_b
    engine.feed(value_a + value_b + pack(event_seal("a", "b", 1)))
    engine.process()
    anomaly = [a for a in engine.anomalies if a.kind == "reencoded"]
    assert anomaly and anomaly[0].row == 0
    receipt = engine.receipts[("a", "b")]
    assert len(receipt.rows[0].variants) == 2
    assert receipt.rows[0].raw_digest == receipt.rows[0].variants[0]
    assert receipt.rows[0].variant_spans[0] == (receipt.rows[0].start, receipt.rows[0].end)


def test_several_batches_for_same_device_do_not_mix():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b1", 1, ["x"]),
            event_dict("a", "b2", 1, ["x", "y"]),
            event_row("a", "b1", 0, [1], version=1),
            event_row("a", "b2", 0, [1, 2], version=1),
            event_seal("a", "b2", 1),
        ],
    )
    assert ("a", "b1") not in engine.receipts
    assert engine.receipts[("a", "b2")].rows[0].columns == ("x", "y")


def test_row_before_dict_waits_then_resolves_own_columns():
    engine = DeliveryEngine()
    drive(engine, [event_row("a", "b", 0, [5], version=3)])
    status_before = engine.status("a", "b")
    assert status_before.missing_dict_versions == (3,)
    assert status_before.unresolved_rows == (0,)
    drive(engine, [event_dict("a", "b", 3, ["amount"])])
    assert engine.status("a", "b").unresolved_rows == ()
    assert engine.status("a", "b").missing_dict_versions == ()
    drive(engine, [event_seal("a", "b", 1)])
    assert engine.receipts[("a", "b")].rows[0].columns == ("amount",)


def test_inline_columns_do_not_need_dict():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_row("a", "b", 0, [5], columns=["order_id"]),
            event_seal("a", "b", 1),
        ],
    )
    assert engine.receipts[("a", "b")].rows[0].dict_version is None
    assert engine.receipts[("a", "b")].rows[0].columns == ("order_id",)


def test_truncation_resume_from_last_cursor_is_exact():
    engine = DeliveryEngine()
    events = [
        event_dict("a", "b", 1, ["x"]),
        event_row("a", "b", 0, [1], version=1),
        event_seal("a", "b", 1),
    ]
    data = b"".join(pack(event) for event in events)
    engine.feed(data[:-1])
    consumed = engine.process()
    assert len(consumed) == 2
    engine.end_of_stream()
    kinds = [anomaly.kind for anomaly in engine.anomalies]
    assert kinds == ["truncated"]
    assert engine.cursor == consumed[-1].end
    # reconnect and replay from the exact consumed position
    engine.resume(consumed[-1].end)
    engine.feed(data[consumed[-1].end :])
    engine.process()
    receipt = engine.receipts[("a", "b")]
    assert len(receipt.rows) == 1
    assert receipt.rows[0].start == consumed[0].end


def test_seal_digest_requires_exact_rows_and_rejects_tampering():
    rows = {0: [1], 1: [2]}
    digest = compute_batch_digest("a", "b", rows)
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b", 1, ["x"]),
            event_row("a", "b", 0, [1], version=1),
            event_seal("a", "b", 2, digest=digest),
        ],
    )
    assert ("a", "b") not in engine.receipts
    assert engine.status("a", "b").sealed
    assert engine.status("a", "b").missing_ranges == ((1, 1),)
    drive(engine, [event_row("a", "b", 1, [2], version=1)])
    receipt = engine.receipts[("a", "b")]
    assert receipt.digest == digest


def test_seal_digest_mismatch_is_reported_and_not_confirmed():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b", 1, ["x"]),
            event_row("a", "b", 0, [1], version=1),
            event_seal("a", "b", 1, digest=b"\0" * 16),
        ],
    )
    kinds = [anomaly.kind for anomaly in engine.anomalies]
    assert "seal_mismatch" in kinds
    assert ("a", "b") not in engine.receipts


def test_seal_before_all_rows_and_rows_before_seal_both_work():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_seal("a", "b", 1),
            event_dict("a", "b", 1, ["x"]),
            event_row("a", "b", 0, [2], version=1),
        ],
    )
    assert ("a", "b") in engine.receipts


def test_dict_correction_changes_later_rows_and_is_evidenced():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b", 1, ["x"]),
            event_row("a", "b", 0, [1], version=1),
            event_dict("a", "b", 1, ["y"]),
            event_row("a", "b", 1, [2], version=1),
            event_seal("a", "b", 2),
        ],
    )
    assert engine.anomalies[-1].kind == "dict_correction"
    receipt = engine.receipts[("a", "b")]
    assert receipt.rows[0].columns == ("x",)
    assert receipt.rows[1].columns == ("y",)


def test_row_may_not_borrow_another_batch_dictionary():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b2", 9, ["x", "y"]),
            event_row("a", "b1", 0, [3], version=9),
        ],
    )
    status = engine.status("a", "b1")
    assert status.missing_dict_versions == (9,)
    assert status.unresolved_rows == (0,)


def test_chunked_feeding_produces_identical_receipts():
    events = [
        event_dict("a", "b", 1, ["x"]),
        event_row("a", "b", 0, [1], version=1),
        event_seal("a", "b", 1),
    ]
    whole = DeliveryEngine()
    drive(whole, events)
    reference = whole.receipts[("a", "b")]
    for chunk in (1, 2, 3, 5):
        engine = DeliveryEngine()
        drive(engine, events, chunk=chunk)
        receipt = engine.receipts[("a", "b")]
        assert receipt.rows[0].value_digest == reference.rows[0].value_digest
        assert receipt.rows[0].start == reference.rows[0].start
        assert receipt.rows[0].end == reference.rows[0].end


def test_capacity_blocks_unbounded_pending_rows():
    engine = DeliveryEngine(max_pending_bytes=1750)
    engine.feed(pack(event_dict("a", "b", 1, ["x"])))
    engine.process()
    for item in range(3):
        engine.feed(pack(event_row("a", "b", item, [item], version=1)))
    with pytest.raises(CapacityError):
        engine.process()
    # accepted rows remain inspectable; the rejected event is surfaced, not buffered
    assert engine.status("a", "b").rows_received == 2


def test_capacity_reorders_no_rows_on_failure():
    engine = DeliveryEngine(max_pending_bytes=2000)
    rows = 400
    payload = b"".join(pack(event_row("a", "b", i, [i], columns=["x"])) for i in range(rows))
    engine.feed(payload)
    with pytest.raises(CapacityError):
        engine.process()
    assert engine.status("a", "b").rows_received < rows


def test_receipt_bytes_are_compact_and_bounded():
    engine = DeliveryEngine(max_receipt_bytes=3000)
    for batch in range(20):
        drive(
            engine,
            [
                event_dict("a", f"b{batch}", 1, ["x"]),
                event_row("a", f"b{batch}", 0, [batch], version=1),
                event_seal("a", f"b{batch}", 1),
            ],
        )
    assert len(engine.receipts) < 20
    assert all(len(receipt.rows) == 1 for receipt in engine.receipts.values())


def test_truncated_stream_before_any_object_is_recorded():
    engine = DeliveryEngine()
    engine.feed(b"\x82\xa4type")
    assert engine.process() == []
    engine.end_of_stream()
    assert engine.anomalies[-1].kind == "truncated"
    assert engine.anomalies[-1].offset == 0


def test_resume_at_wrong_offset_is_refused():
    engine = DeliveryEngine()
    drive(engine, [event_dict("a", "b", 1, ["x"])])
    with pytest.raises(ResumeMismatch):
        engine.resume(0)
    engine.feed(pack(event_row("a", "b", 0, [1], version=1)))
    engine.process()
    drive(engine, [event_seal("a", "b", 1)])
    assert engine.receipts[("a", "b")].rows[0].columns == ("x",)


def test_reconnect_mid_batch_replays_tail_without_duplicate_publish():
    engine = DeliveryEngine()
    events = [
        event_dict("a", "b", 1, ["x"]),
        event_row("a", "b", 0, [1], version=1),
        event_row("a", "b", 1, [2], version=1),
        event_seal("a", "b", 2),
    ]
    data = b"".join(pack(event) for event in events)
    split = data.index(pack(events[2]))
    engine.feed(data[: split + 3])  # includes the start of the third event
    consumed = engine.process()
    cursor = consumed[-1].end
    assert cursor < split + 3
    engine.end_of_stream()
    engine.resume(cursor)
    engine.feed(data[cursor:])
    engine.process()
    assert engine.receipts[("a", "b")].rows[1].start == consumed[-1].end


def test_seal_row_count_larger_than_received_keeps_missing_evidence():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_seal("a", "b", 4),
            event_dict("a", "b", 2, ["x"]),
            event_row("a", "b", 1, [1], version=2),
            event_row("a", "b", 3, [3], version=2),
        ],
    )
    status = engine.status("a", "b")
    assert status.sealed
    assert status.rows_expected == 4
    assert status.missing_ranges == ((0, 0), (2, 2))


def test_unresolved_row_keeps_batch_pending_even_if_sealed():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_row("a", "b", 0, [1], version=4),
            event_seal("a", "b", 1),
        ],
    )
    status = engine.status("a", "b")
    assert status.unresolved_rows == (0,)
    assert status.missing_dict_versions == (4,)
    assert ("a", "b") not in engine.receipts


def test_malformed_events_are_rejected():
    engine = DeliveryEngine()
    with pytest.raises(MalformedEvent):
        engine.feed(pack({"type": "row", "device": "a", "batch": "b", "row": 0, "values": [1]}))
        engine.process()
    with pytest.raises(MalformedEvent):
        engine.feed(pack({"type": "nope", "device": "a", "batch": "b"}))
        engine.process()


def test_memory_stays_bounded_while_pressure_arrives():
    import gc
    import tracemalloc

    engine = DeliveryEngine(max_pending_bytes=64 * 1024 * 1024)
    engine.feed(pack(event_dict("long", "L", 1, ["v"])))
    engine.process()
    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    try:
        accepted = 0
        try:
            for index in range(200_000):
                engine.feed(pack(event_row("long", "L", index, [index], version=1)))
                if index % 2000 == 1999:
                    engine.process()
                accepted += 1
        except CapacityError:
            pass
        gc.collect()
        current = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert engine.status("long", "L").rows_received > 60_000
    assert current - baseline < 64 * 1024 * 1024


def test_variant_spans_are_physical_consumption_not_value_identity():
    engine = DeliveryEngine()
    engine.feed(pack(event_dict("a", "b", 1, ["x"])))
    first = pack(event_row("a", "b", 0, [1], version=1))
    engine.feed(first)
    engine.process()
    span0 = engine.status("a", "b")
    second = msgpack.packb(
        {"type": "row", "values": [1], "row": 0, "batch": "b", "device": "a", "dict": 1}
    )
    engine.feed(second + pack(event_seal("a", "b", 1)))
    engine.process()
    receipt = engine.receipts[("a", "b")]
    starts = [start for start, _ in receipt.rows[0].variant_spans]
    assert len(starts) == 2 and starts[0] < starts[1]
    assert span0.rows_received == 1


def test_seal_after_partial_correction_keeps_original_value():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b", 2, ["x"]),
            event_row("a", "b", 0, [10], version=2),
            event_row("a", "b", 0, [12], version=2),
        ],
    )
    assert engine.status("a", "b").conflicts == (0,)
    drive(engine, [event_seal("a", "b", 1)])
    assert ("a", "b") not in engine.receipts
    kinds = {anomaly.kind for anomaly in engine.anomalies}
    assert "conflict" in kinds


def test_same_batch_both_devices_are_distinct():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b", 1, ["x"]),
            event_dict("c", "b", 1, ["y"]),
            event_row("a", "b", 0, [1], version=1),
            event_row("c", "b", 0, [2], version=1),
            event_seal("a", "b", 1),
        ],
    )
    assert engine.receipts[("a", "b")].rows[0].columns == ("x",)
    assert ("c", "b") not in engine.receipts
    assert engine.status("c", "b").rows_received == 1


def test_events_report_disjoint_consecutive_spans():
    events = [
        event_dict("a", "b", 1, ["x"]),
        event_row("a", "b", 0, [1], version=1),
        event_seal("a", "b", 1),
    ]
    engine = DeliveryEngine()
    processed = drive(engine, events)
    assert processed[0].start == 0
    assert all(a.end == b.start for a, b in zip(processed, processed[1:]))
    assert processed[-1].end == len(b"".join(pack(e) for e in events))


def test_duplicate_dict_events_with_same_fields_are_harmless():
    engine = DeliveryEngine()
    drive(
        engine,
        [
            event_dict("a", "b", 4, ["x"]),
            event_dict("a", "b", 4, ["x"]),
            event_row("a", "b", 0, [1], version=4),
            event_seal("a", "b", 1),
        ],
    )
    assert ("a", "b") in engine.receipts


def test_seal_digest_does_not_depend_on_row_arrival_order():
    values = {0: [1], 1: [2], 2: [3]}
    digest = compute_batch_digest("a", "b", values)
    for order in ((0, 1, 2), (2, 0, 1), (1, 2, 0)):
        engine = DeliveryEngine()
        engine.feed(pack(event_dict("a", "b", 1, ["x"])))
        engine.feed(pack(event_seal("a", "b", 3, digest=digest)))
        for index in order:
            engine.feed(pack(event_row("a", "b", index, values[index], version=1)))
        engine.process()
        receipt = engine.receipts[("a", "b")]
        assert receipt.digest == digest
        assert [row.row for row in receipt.rows] == [0, 1, 2]


def test_confirmed_batch_releases_pending_metadata():
    engine = DeliveryEngine()
    before = engine._pending_bytes
    drive(
        engine,
        [
            event_dict("a", "b", 1, ["x"]),
            event_row("a", "b", 0, [1], version=1),
            event_seal("a", "b", 1),
        ],
    )
    assert engine._pending_bytes == before
    receipt = engine.receipts[("a", "b")]
    assert receipt.rows[0].columns == ("x",)


def test_evicted_receipt_is_evidence_not_silence():
    engine = DeliveryEngine(max_receipt_bytes=1000)
    for batch in range(5):
        drive(
            engine,
            [
                event_dict("a", f"b{batch}", 1, ["x"]),
                event_row("a", f"b{batch}", 0, [batch], version=1),
                event_seal("a", f"b{batch}", 1),
            ],
        )
    assert len(engine.receipts) < 5
    assert any(a.kind == "receipt_evicted" for a in engine.anomalies)


def test_failed_event_advances_consumed_cursor_without_partial_state():
    engine = DeliveryEngine()
    engine.feed(pack(event_dict("a", "b", 1, ["x"])))
    engine.process()
    start = engine.cursor
    bad = pack({"type": "row", "device": "a", "batch": "b", "row": 1})
    engine.feed(bad + pack(event_row("a", "b", 0, [1], version=1)))
    with pytest.raises(MalformedEvent):
        engine.next_event()
    assert engine.cursor == start + len(bad)
    assert engine.status("a", "b").rows_received == 0
    engine.process()
    assert engine.status("a", "b").rows_received == 1


def test_capacity_failure_rolls_back_that_event_only():
    engine = DeliveryEngine(max_pending_bytes=1750)
    drive(
        engine,
        [
            event_dict("a", "b", 1, ["x"]),
            event_row("a", "b", 0, [0], version=1),
            event_row("a", "b", 1, [1], version=1),
        ],
    )
    engine.feed(pack(event_row("a", "b", 2, [2], version=1)))
    with pytest.raises(CapacityError):
        engine.process()
    assert engine.status("a", "b").rows_received == 2
    # the rejected bytes were consumed, so resume does not replay them
    assert engine.cursor == len(
        b"".join(
            pack(events)
            for events in [
                event_dict("a", "b", 1, ["x"]),
                event_row("a", "b", 0, [0], version=1),
                event_row("a", "b", 1, [1], version=1),
                event_row("a", "b", 2, [2], version=1),
            ]
        )
    )
