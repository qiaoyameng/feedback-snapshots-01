"""Marshmallow (de)serialization for ledger events.

Two wire formats are understood:

* the **legacy finance file** keeps one activity per record with a two-decimal
  text ``amount`` (``LegacyIssueSchema``);
* the **new monthly report** wraps every change in a typed envelope carrying
  explicit per-step quantiles (the ``*Schema`` classes below, dispatched by
  their ``type`` field).

All money goes through :class:`marshmallow.fields.Decimal` with
``as_string=True`` and ``places=2``, so the wire text is the exact cent value.
"""

from __future__ import annotations

import hashlib
import json
import decimal
from datetime import datetime
from decimal import Decimal

from marshmallow import Schema, ValidationError, post_load, validates_schema
from marshmallow import fields

from .models import (
    ApprovalIssueEvent,
    CorrectionEvent,
    LegacyIssueEvent,
    MoveMonthEvent,
    PublishedSnapshot,
    RefundEvent,
    ReissueEvent,
    ResignEvent,
    StepShare,
)

TYPE_FIELD = "type"


class Money(fields.Decimal):
    """Two-decimal money, text on the wire and ``Decimal`` in memory.

    Quantization is strict: a value with a sub-cent exponent is rejected
    rather than silently rounded, so the wire text and the book cannot
    disagree.
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__(places=2, as_string=True, allow_nan=False, **kwargs)

    def _deserialize(self, value, attr, data, **kwargs):
        try:
            candidate = Decimal(str(value))
        except (decimal.InvalidOperation, ValueError) as error:
            raise self.make_error("invalid") from error
        if candidate.is_finite() and candidate.as_tuple().exponent < -2:
            raise ValidationError(
                "money amount cannot use more than two decimal places"
            )
        return super()._deserialize(value, attr, data, **kwargs)


def _validate_month(value: str) -> None:
    try:
        datetime.strptime(value, "%Y-%m")
    except (TypeError, ValueError) as exc:
        raise ValidationError("month must use YYYY-MM format") from exc


class StepShareSchema(Schema):
    step = fields.String(required=True, validate=fields.validate.Length(min=1))
    amount = Money(required=True, validate=fields.validate.Range(min=0))

    @post_load
    def _to_model(self, data, **_kwargs: object) -> StepShare:
        return StepShare(step=data["step"], amount=data["amount"])


class _BaseEventSchema(Schema):
    event_id = fields.String(required=True, validate=fields.validate.Length(min=1))
    activity_id = fields.String(
        required=True, validate=fields.validate.Length(min=1)
    )
    month = fields.String(required=True)

    @validates_schema
    def _check_month(self, data, **_kwargs: object) -> None:
        if "month" in data:
            _validate_month(data["month"])


class _ShareEventSchema(_BaseEventSchema):
    shares = fields.Nested(StepShareSchema, many=True, required=True)

    @validates_schema
    def _check_shares(self, data, **_kwargs: object) -> None:
        shares = data.get("shares")
        if not shares:
            raise ValidationError("shares must not be empty", field_name="shares")
        steps = [share.step for share in shares]
        if len(set(steps)) != len(steps):
            raise ValidationError("duplicate step in shares", field_name="shares")


class LegacyIssueSchema(Schema):
    """Old-contract record: activity-level amount, no step detail.

    A negative amount is a legacy refund against the implicit step.  Records
    carry no event id, so one is derived deterministically from the natural
    key (activity, month, amount): re-reading the same old file yields the
    same id and the refund is never applied twice.
    """

    event_id = fields.String(load_default=None)
    type = fields.Constant("legacy_issue")
    activity_id = fields.String(
        required=True, validate=fields.validate.Length(min=1)
    )
    month = fields.String(required=True)
    amount = Money(required=True)

    @validates_schema
    def _check_month(self, data, **_kwargs: object) -> None:
        if "month" in data:
            _validate_month(data["month"])

    @post_load
    def _to_model(self, data, **_kwargs: object) -> LegacyIssueEvent:
        event_id = data["event_id"] or _legacy_event_id(
            data["activity_id"], data["month"], data["amount"]
        )
        return LegacyIssueEvent(
            event_id=event_id,
            activity_id=data["activity_id"],
            kind="legacy_issue",
            month=data["month"],
            amount=data["amount"],
        )


class ApprovalIssueSchema(_ShareEventSchema):
    type = fields.Constant("approval_issue")

    @post_load
    def _to_model(self, data, **_kwargs: object) -> ApprovalIssueEvent:
        return ApprovalIssueEvent(
            event_id=data["event_id"],
            activity_id=data["activity_id"],
            kind="approval_issue",
            month=data["month"],
            shares=tuple(data["shares"]),
        )


class ResignSchema(_ShareEventSchema):
    type = fields.Constant("resign")

    @post_load
    def _to_model(self, data, **_kwargs: object) -> ResignEvent:
        return ResignEvent(
            event_id=data["event_id"],
            activity_id=data["activity_id"],
            kind="resign",
            month=data["month"],
            shares=tuple(data["shares"]),
        )


class ReissueSchema(_ShareEventSchema):
    type = fields.Constant("reissue")

    @post_load
    def _to_model(self, data, **_kwargs: object) -> ReissueEvent:
        return ReissueEvent(
            event_id=data["event_id"],
            activity_id=data["activity_id"],
            kind="reissue",
            month=data["month"],
            shares=tuple(data["shares"]),
        )


class RefundSchema(_ShareEventSchema):
    type = fields.Constant("refund")

    @post_load
    def _to_model(self, data, **_kwargs: object) -> RefundEvent:
        return RefundEvent(
            event_id=data["event_id"],
            activity_id=data["activity_id"],
            kind="refund",
            month=data["month"],
            shares=tuple(data["shares"]),
        )


class CorrectionSchema(_ShareEventSchema):
    type = fields.Constant("correction")
    target_month = fields.String(required=True)

    @validates_schema
    def _check_target(self, data, **_kwargs: object) -> None:
        if "target_month" in data:
            _validate_month(data["target_month"])

    @post_load
    def _to_model(self, data, **_kwargs: object) -> CorrectionEvent:
        return CorrectionEvent(
            event_id=data["event_id"],
            activity_id=data["activity_id"],
            kind="correction",
            month=data["month"],
            target_month=data["target_month"],
            shares=tuple(data["shares"]),
        )


class MoveMonthSchema(_BaseEventSchema):
    type = fields.Constant("move_month")
    steps = fields.List(
        fields.String(validate=fields.validate.Length(min=1)), required=True
    )
    target_month = fields.String(required=True)

    @validates_schema
    def _check_target(self, data, **_kwargs: object) -> None:
        if "target_month" in data:
            _validate_month(data["target_month"])
        if not data.get("steps"):
            raise ValidationError("steps must not be empty", field_name="steps")
        if len(set(data.get("steps", ()))) != len(data.get("steps", ())):
            raise ValidationError("duplicate step in steps", field_name="steps")

    @post_load
    def _to_model(self, data, **_kwargs: object) -> MoveMonthEvent:
        return MoveMonthEvent(
            event_id=data["event_id"],
            activity_id=data["activity_id"],
            kind="move_month",
            month=data["month"],
            steps=tuple(data["steps"]),
            target_month=data["target_month"],
        )


class SnapshotSchema(Schema):
    """Frozen monthly view, persisted in the store sidecar."""

    month = fields.String(required=True)
    seq = fields.Integer(required=True)
    positions = fields.Dict(
        keys=fields.String(),
        values=fields.Dict(
            keys=fields.String(),
            values=Money(required=True),
        ),
        required=True,
    )

    @post_load
    def _to_model(self, data, **_kwargs: object) -> PublishedSnapshot:
        return PublishedSnapshot(
            month=data["month"], seq=data["seq"], positions=data["positions"]
        )


_ENVELOPE_SCHEMAS = {
    "approval_issue": ApprovalIssueSchema,
    "resign": ResignSchema,
    "reissue": ReissueSchema,
    "refund": RefundSchema,
    "correction": CorrectionSchema,
    "move_month": MoveMonthSchema,
}


def _legacy_event_id(activity_id: str, month: str, amount: Decimal) -> str:
    digest = hashlib.sha256(
        json.dumps(
            {"activity_id": activity_id, "month": month, "amount": str(amount)},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return f"legacy-{digest[:16]}"


def load_event(record: dict) -> object:
    """Load one new-format envelope into a typed event model."""
    event_type = record.get(TYPE_FIELD)
    schema_cls = _ENVELOPE_SCHEMAS.get(event_type)
    if schema_cls is None:
        raise ValidationError(
            f"unknown event type: {event_type!r}", field_name=TYPE_FIELD
        )
    return _load_schema(schema_cls).load(record)


def load_events(records: list[dict]) -> list[object]:
    return [load_event(record) for record in records]


def load_legacy_record(record: dict) -> LegacyIssueEvent:
    """Load one old-contract activity record."""
    return _load_schema(LegacyIssueSchema).load(record)


def load_legacy_records(records: list[dict]) -> list[LegacyIssueEvent]:
    return [load_legacy_record(record) for record in records]


_DUMP_SCHEMAS = {
    "approval_issue": ApprovalIssueSchema,
    "resign": ResignSchema,
    "reissue": ReissueSchema,
    "refund": RefundSchema,
    "correction": CorrectionSchema,
    "move_month": MoveMonthSchema,
    "legacy_issue": LegacyIssueSchema,
}

_SCHEMA_INSTANCES: dict[type[Schema], Schema] = {}


def _load_schema(schema_cls: type[Schema]) -> Schema:
    """Return a cached schema instance.

    Marshmallow resolves and binds fields on first use, so reusing one
    instance keeps a 100k-event replay from paying that cost per record.
    """
    instance = _SCHEMA_INSTANCES.get(schema_cls)
    if instance is None:
        instance = schema_cls()
        _SCHEMA_INSTANCES[schema_cls] = instance
    return instance


def dump_event(event: object) -> dict:
    """Serialize an event model back to its wire envelope."""
    schema_cls = _DUMP_SCHEMAS[event.kind]
    payload = _load_schema(schema_cls).dump(event)
    payload[TYPE_FIELD] = event.kind
    return payload


def dump_events(events: list[object]) -> list[dict]:
    return [dump_event(event) for event in events]
