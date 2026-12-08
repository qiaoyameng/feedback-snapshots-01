"""Marshmallow schema behaviour: loading, dumping and validation errors."""

from __future__ import annotations

from decimal import Decimal

import pytest
from marshmallow import ValidationError

from stepledger import (
    ApprovalIssueSchema,
    LegacyIssueSchema,
    StepShareSchema,
    dump_event,
    load_event,
    load_legacy_record,
)
from stepledger.schemas import SnapshotSchema

from .conftest import event, legacy, share


def test_money_loads_two_decimal_text_as_decimal():
    loaded = StepShareSchema().load(share("X", "0.05"))
    assert loaded.amount == Decimal("0.05")
    assert isinstance(loaded.amount, Decimal)


def test_money_dumps_back_to_two_decimal_text():
    record = share("X", "0.05")
    dumped = StepShareSchema().dump(StepShareSchema().load(record))
    assert dumped == {"step": "X", "amount": "0.05"}
    assert isinstance(dumped["amount"], str)


def test_money_rejects_more_than_two_places():
    with pytest.raises(ValidationError):
        StepShareSchema().load(share("X", "0.005"))


def test_share_rejects_negative_amount():
    with pytest.raises(ValidationError):
        StepShareSchema().load(share("X", "-0.01"))


def test_legacy_record_round_trips_and_derives_event_id():
    model = load_legacy_record(legacy("A", "2026-01", "0.05"))
    assert model.activity_id == "A"
    assert model.amount == Decimal("0.05")
    dumped = dump_event(model)
    assert dumped["type"] == "legacy_issue"
    assert dumped["amount"] == "0.05"
    # deterministic id from natural key
    again = load_legacy_record(legacy("A", "2026-01", "0.05"))
    assert again.event_id == model.event_id


def test_legacy_refund_uses_signed_amount():
    issue = load_legacy_record(legacy("A", "2026-01", "0.05"))
    refund = load_legacy_record(legacy("A", "2026-01", "-0.01"))
    assert refund.amount == Decimal("-0.01")
    assert refund.event_id != issue.event_id


def test_legacy_rejects_bad_month():
    with pytest.raises(ValidationError):
        LegacyIssueSchema().load(legacy("A", "2026-13", "0.05"))


def test_approval_issue_loads_all_step_quantiles():
    record = event(
        "approval_issue",
        "e1",
        "A",
        "2026-01",
        shares=[share("X", "0.02"), share("Y", "0.02"), share("Z", "0.01")],
    )
    model = load_event(record)
    assert tuple(s.step for s in model.shares) == ("X", "Y", "Z")
    assert sum((s.amount for s in model.shares), Decimal("0.00")) == Decimal(
        "0.05"
    )


def test_envelope_round_trips_through_dump():
    record = event(
        "resign",
        "e2",
        "A",
        "2026-01",
        shares=[share("X", "0.03"), share("Y", "0.02")],
    )
    model = load_event(record)
    assert dump_event(model) == {
        "type": "resign",
        "event_id": "e2",
        "activity_id": "A",
        "month": "2026-01",
        "shares": [
            {"step": "X", "amount": "0.03"},
            {"step": "Y", "amount": "0.02"},
        ],
    }


def test_unknown_event_type_is_rejected():
    with pytest.raises(ValidationError):
        load_event({"type": "mystery", "event_id": "x", "activity_id": "A"})


def test_duplicate_step_in_shares_is_rejected():
    record = event(
        "approval_issue",
        "e1",
        "A",
        "2026-01",
        shares=[share("X", "0.01"), share("X", "0.02")],
    )
    with pytest.raises(ValidationError):
        load_event(record)


def test_empty_shares_are_rejected():
    with pytest.raises(ValidationError):
        load_event(event("refund", "e1", "A", "2026-01", shares=[]))


def test_move_month_requires_target_month_and_steps():
    with pytest.raises(ValidationError):
        load_event(
            event(
                "move_month",
                "e1",
                "A",
                "2026-01",
                steps=[],
                target_month="2026-02",
            )
        )
    with pytest.raises(ValidationError):
        load_event(
            event("move_month", "e1", "A", "2026-01", steps=["X"])
        )


def test_correction_validates_target_month():
    with pytest.raises(ValidationError):
        load_event(
            event(
                "correction",
                "e1",
                "A",
                "2026-03",
                target_month="not-a-month",
                shares=[share("Y", "0.01")],
            )
        )


def test_snapshot_schema_preserves_money_text():
    payload = {
        "month": "2026-01",
        "seq": 7,
        "positions": {"A": {"X": "0.02", "Y": "0.03"}},
    }
    snapshot = SnapshotSchema().load(payload)
    assert snapshot.positions["A"]["X"] == Decimal("0.02")
    assert SnapshotSchema().dump(snapshot)["positions"]["A"] == {
        "X": "0.02",
        "Y": "0.03",
    }


def test_float_input_is_not_silently_trusted():
    # marshmallow casts floats via str; the field still quantizes to cents
    loaded = ApprovalIssueSchema().load(
        {
            "type": "approval_issue",
            "event_id": "e1",
            "activity_id": "A",
            "month": "2026-01",
            "shares": [{"step": "X", "amount": 0.02}],
        }
    )
    assert loaded.shares[0].amount == Decimal("0.02")
