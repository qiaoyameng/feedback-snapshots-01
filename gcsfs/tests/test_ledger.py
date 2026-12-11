"""Tests for the event-sourced inventory ledger.

The scenarios follow the warehouse story directly: two zones filing intake
slips with identical attachments, a withdrawal issued for only one zone, a
two-leg transfer work order, idempotent re-delivery, and reopening an archive
that stores each attachment body only once.
"""

import pytest

from gcsfs.ledger import (
    EVENT_INTAKE,
    EVENT_TRANSFER_IN,
    EVENT_TRANSFER_OUT,
    EVENT_WITHDRAWAL,
    AttachmentStore,
    InventoryLedger,
    LedgerArchive,
    LedgerError,
)

SOUTH = "south"
NORTH = "north"
SUBJECT = "X"
ATTACHMENT = b"material X attachment body"


def build_two_zone_ledger():
    """South holds 8, north holds 6, both backed by one attachment body."""
    ledger = InventoryLedger()
    south = ledger.record_intake(
        SOUTH, SUBJECT, 8, slip_id="south-original", body=ATTACHMENT
    )
    north = ledger.record_intake(
        NORTH, SUBJECT, 6, slip_id="north-original", body=ATTACHMENT
    )
    return ledger, south, north


def test_identical_attachments_remain_independent_intakes():
    ledger, south, north = build_two_zone_ledger()

    assert ledger.balance(SOUTH, SUBJECT) == 8
    assert ledger.balance(NORTH, SUBJECT) == 6
    assert ledger.balances(SUBJECT) == {NORTH: 6, SOUTH: 8}

    # The receiving desk must not merge the two zones on identical paperwork.
    assert south.event_id != north.event_id
    assert south.zone != north.zone
    assert south.generation == 1 and north.generation == 1
    assert south.attachment_id == north.attachment_id
    assert len(ledger.attachments) == 1
    assert ledger.attachment_for(south) == ATTACHMENT
    assert ledger.attachment_for(north) == ATTACHMENT
    assert {event.event_id for event in ledger.find_events(NORTH, SUBJECT)} == {
        "north-original"
    }


def test_withdrawal_targets_only_named_zone_and_slip():
    ledger, _, _ = build_two_zone_ledger()

    ledger.record_withdrawal(
        SOUTH, SUBJECT, slip_id="south-withdrawal", origin_slip_id="south-original"
    )

    # Only the south warehouse received a withdrawal slip.
    assert ledger.balance(SOUTH, SUBJECT) == 0
    assert ledger.balance(NORTH, SUBJECT) == 6

    # A withdrawal cannot reach into another zone's intake slip.
    with pytest.raises(LedgerError):
        ledger.record_withdrawal(
            NORTH,
            SUBJECT,
            slip_id="bogus",
            origin_slip_id="south-original",
        )


def test_event_log_survives_a_missing_daily_report():
    ledger, _, _ = build_two_zone_ledger()

    # Simulate the north daily report omitting its six pieces: the published
    # balance is derived from the log, not from the report.
    replayed = InventoryLedger.from_events(ledger.events)
    assert replayed.balance(NORTH, SUBJECT) == 6
    assert replayed.balances(SUBJECT) == {NORTH: 6, SOUTH: 8}


def test_single_transfer_leg_does_not_move_published_balances():
    ledger, _, _ = build_two_zone_ledger()

    ledger.record_transfer_leg(
        transfer_id="t1",
        source_zone=SOUTH,
        destination_zone=NORTH,
        subject=SUBJECT,
        quantity=3,
        leg="out",
    )

    assert ledger.transfer_status("t1") == {"out"}
    assert ledger.is_transfer_applied("t1") is False
    assert ledger.balance(SOUTH, SUBJECT) == 8
    assert ledger.balance(NORTH, SUBJECT) == 6


def test_balances_change_only_when_second_leg_arrives():
    ledger, _, _ = build_two_zone_ledger()

    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    inbound = ledger.record_transfer_leg(
        "t1", SOUTH, NORTH, SUBJECT, 3, leg="in"
    )

    assert ledger.transfer_status("t1") == {"out", "in"}
    assert ledger.is_transfer_applied("t1") is True
    assert ledger.balance(SOUTH, SUBJECT) == 5
    assert ledger.balance(NORTH, SUBJECT) == 9
    assert inbound.type == EVENT_TRANSFER_IN

    # The two declarations cross-identify each other.
    out_event = ledger.find_events(SOUTH, SUBJECT, type=EVENT_TRANSFER_OUT)[0]
    assert out_event.counterpart_zone == NORTH
    assert inbound.counterpart_zone == SOUTH
    assert out_event.transfer_id == inbound.transfer_id == "t1"


def test_withdrawing_north_original_keeps_transferred_in_lot():
    ledger, _, _ = build_two_zone_ledger()
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="in")

    ledger.record_withdrawal(
        NORTH, SUBJECT, slip_id="north-withdrawal", origin_slip_id="north-original"
    )

    # The original 6 retire; the 3 transferred in remain.
    assert ledger.balance(NORTH, SUBJECT) == 3
    assert ledger.balance(SOUTH, SUBJECT) == 5
    remaining_lots = [lot for lot in ledger.lots(NORTH, SUBJECT) if lot.remaining]
    assert len(remaining_lots) == 1
    assert remaining_lots[0].source_transfer_id == "t1"
    assert remaining_lots[0].remaining == 3


def test_redelivering_withdrawn_intake_does_not_revive_balance():
    ledger, south_intake, _ = build_two_zone_ledger()
    ledger.record_withdrawal(
        SOUTH, SUBJECT, slip_id="w1", origin_slip_id="south-original"
    )
    event_count = len(ledger.events)

    # Re-posting the original paperwork after withdrawal is a no-op.
    redelivered = ledger.record_intake(
        SOUTH, SUBJECT, 8, slip_id="south-original", body=ATTACHMENT
    )

    assert redelivered is south_intake
    assert len(ledger.events) == event_count
    assert ledger.balance(SOUTH, SUBJECT) == 0
    assert ledger.balance(NORTH, SUBJECT) == 6


def test_redelivered_transfer_legs_do_not_accumulate_twice():
    ledger, _, _ = build_two_zone_ledger()
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="in")
    event_count = len(ledger.events)

    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="in")
    ledger.record_withdrawal(
        NORTH, SUBJECT, slip_id="w-north", origin_slip_id="north-original"
    )
    ledger.record_withdrawal(
        NORTH, SUBJECT, slip_id="w-north", origin_slip_id="north-original"
    )

    assert len(ledger.events) == event_count + 1
    assert ledger.balance(SOUTH, SUBJECT) == 5
    assert ledger.balance(NORTH, SUBJECT) == 3


def test_south_only_withdrawal_without_transfer_leaves_north_full():
    ledger, _, _ = build_two_zone_ledger()
    assert ledger.transfer_status("never-started") == set()

    ledger.record_withdrawal(
        SOUTH,
        SUBJECT,
        slip_id="south-independent-withdrawal",
        origin_slip_id="south-original",
    )

    assert ledger.balance(SOUTH, SUBJECT) == 0
    assert ledger.balance(NORTH, SUBJECT) == 6
    north_lots = ledger.lots(NORTH, SUBJECT)
    assert len(north_lots) == 1
    assert north_lots[0].lot_id == "north-original"
    assert north_lots[0].remaining == 6


def test_lookups_by_zone_subject_and_generation():
    ledger, south_intake, north_intake = build_two_zone_ledger()
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="in")
    ledger.record_withdrawal(
        SOUTH, SUBJECT, slip_id="w1", origin_slip_id="south-original"
    )

    # Original intake slips are recoverable by zone and generation.
    assert ledger.find_events(SOUTH, SUBJECT, generation=1) == [south_intake]
    assert ledger.find_events(NORTH, SUBJECT, generation=1) == [north_intake]

    # Withdrawal receipts are recoverable by their own generation.
    withdrawals = ledger.find_events(SOUTH, SUBJECT, type=EVENT_WITHDRAWAL)
    assert len(withdrawals) == 1
    assert withdrawals[0].generation == 3
    assert withdrawals[0].origin_event_id == "south-original"

    # Transfer receipts are recoverable by zone and generation.
    outbound = ledger.find_events(SOUTH, SUBJECT, type=EVENT_TRANSFER_OUT)
    inbound = ledger.find_events(NORTH, SUBJECT, type=EVENT_TRANSFER_IN)
    assert len(outbound) == len(inbound) == 1
    assert outbound[0].generation == 2 and inbound[0].generation == 2

    # Attachment bodies are recoverable through the intake facts.
    assert ledger.attachment_for(south_intake) == ATTACHMENT
    assert ledger.attachment_for(north_intake) == ATTACHMENT


def test_archive_holds_one_body_and_reopens_independent_facts(tmp_path):
    ledger, _, _ = build_two_zone_ledger()
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="in")
    ledger.record_withdrawal(
        SOUTH,
        SUBJECT,
        slip_id="w1",
        origin_slip_id="south-original",
        quantity=3,
    )

    raw = LedgerArchive.serialize(ledger)
    assert len(raw["attachments"]) == 1

    archive_path = tmp_path / "ledger.json"
    LedgerArchive.save(ledger, str(archive_path))
    reopened = LedgerArchive.open(str(archive_path))

    assert reopened.balances(SUBJECT) == {NORTH: 9, SOUTH: 2}
    assert len(reopened.find_events(type=EVENT_WITHDRAWAL)) == 1
    intakes = reopened.find_events(type=EVENT_INTAKE)
    assert {event.zone for event in intakes} == {SOUTH, NORTH}
    assert {event.event_id for event in intakes} == {
        "south-original",
        "north-original",
    }
    assert len({event.attachment_id for event in intakes}) == 1
    assert len(reopened.attachments) == 1
    for event in intakes:
        assert reopened.attachment_for(event) == ATTACHMENT


def test_full_saga_replays_to_identical_state():
    ledger, _, _ = build_two_zone_ledger()
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="in")
    ledger.record_withdrawal(
        SOUTH, SUBJECT, slip_id="w1", origin_slip_id="south-original"
    )
    ledger.record_withdrawal(
        NORTH, SUBJECT, slip_id="w2", origin_slip_id="north-original"
    )

    replayed = InventoryLedger.from_events(
        list(ledger.events), attachments=ledger.attachments
    )

    assert replayed.balances(SUBJECT) == ledger.balances(SUBJECT)
    assert replayed.balance(NORTH, SUBJECT) == 3
    assert replayed.balance(SOUTH, SUBJECT) == 0
    assert len(replayed.events) == len(ledger.events)


def test_over_withdrawal_and_unknown_attachment_are_rejected():
    ledger, _, _ = build_two_zone_ledger()

    with pytest.raises(LedgerError):
        ledger.record_withdrawal(
            SOUTH,
            SUBJECT,
            slip_id="too-much",
            origin_slip_id="south-original",
            quantity=9,
        )
    with pytest.raises(LedgerError):
        ledger.record_intake(
            NORTH, SUBJECT, 1, slip_id="dangling", attachment_id="missing"
        )
    with pytest.raises(LedgerError):
        ledger.record_intake(NORTH, SUBJECT, 0, slip_id="zero")


def test_transfer_cannot_exceed_available_balance():
    ledger, _, _ = build_two_zone_ledger()
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 9, leg="out")

    with pytest.raises(LedgerError):
        ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 9, leg="in")
    assert ledger.balance(SOUTH, SUBJECT) == 8
    assert ledger.balance(NORTH, SUBJECT) == 6


def test_attachment_store_is_content_addressed():
    store = AttachmentStore()
    first = store.put(ATTACHMENT)
    second = store.put(bytes(ATTACHMENT))

    assert first == second
    assert len(store) == 1
    assert store.get(first) == ATTACHMENT
    with pytest.raises(LedgerError):
        store.get("unknown")
    with pytest.raises(TypeError):
        store.put("not bytes")


def test_withdrawal_validates_its_target_lot():
    ledger, _, _ = build_two_zone_ledger()

    with pytest.raises(LedgerError):
        ledger.record_withdrawal(
            SOUTH, SUBJECT, slip_id="w-missing", origin_slip_id="no-such-slip"
        )
    with pytest.raises(LedgerError):
        ledger.record_withdrawal(
            SOUTH,
            SUBJECT,
            slip_id="w-zero",
            origin_slip_id="south-original",
            quantity=0,
        )


def test_transfer_leg_arguments_are_validated():
    ledger, _, _ = build_two_zone_ledger()

    with pytest.raises(LedgerError):
        ledger.record_transfer_leg("t-bad", SOUTH, NORTH, SUBJECT, 0, leg="out")
    with pytest.raises(LedgerError):
        ledger.record_transfer_leg("t-bad", SOUTH, NORTH, SUBJECT, 3, leg="sideways")


def test_events_without_attachments_report_none_body():
    ledger, _, _ = build_two_zone_ledger()
    ledger.record_transfer_leg("t1", SOUTH, NORTH, SUBJECT, 3, leg="out")
    outbound = ledger.find_events(type=EVENT_TRANSFER_OUT)[0]

    assert ledger.attachment_for(outbound) is None


def test_archive_rejects_unknown_version():
    ledger, _, _ = build_two_zone_ledger()
    raw = LedgerArchive.serialize(ledger)
    raw["version"] = 999

    with pytest.raises(LedgerError):
        LedgerArchive.deserialize(raw)
