"""Marshmallow wire contracts for the two metering generations.

Request schemas validate and normalize inbound payloads.  Presence (key absent
vs explicit ``null``) is decided by the gateway against the raw mapping because
marshmallow's missing-default machinery cannot distinguish "key absent" from
"key present but null" by itself.

Response schemas define the verifiable shapes of:

* the genuine old report row (flat numeric ``grams``);
* the new ledger row (amount-style ``quantity: {amount, unit}``);
* conflict records naming both sources.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from marshmallow import EXCLUDE, Schema, ValidationError, fields, missing, validates
from marshmallow import validate as marshmallow_validate

from .quantity import QuantityError, clean_decimal, coerce_decimal, parse_unit


def _require_nonempty(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("must not be empty")


class DecimalAmountField(fields.Field[Decimal]):
    """Decimal field that parses scalars via ``Decimal(str(value))``."""

    def _deserialize(
        self, value: Any, attr: str | None, data: Any, **kwargs: Any
    ) -> Decimal:
        try:
            return coerce_decimal(value, field=attr or "amount")
        except QuantityError as exc:
            raise ValidationError(str(exc)) from exc

    def _serialize(
        self, value: Any, attr: str | None, obj: Any, **kwargs: Any
    ) -> str | None:
        if value is None:
            return None
        return str(
            clean_decimal(value)
            if isinstance(value, Decimal)
            else coerce_decimal(value)
        )


class GramsNumberField(fields.Field[int | float | None]):
    """Serialize canonical grams as a native JSON number (integral -> int)."""

    def _serialize(
        self, value: Any, attr: str | None, obj: Any, **kwargs: Any
    ) -> int | float | None:
        if value is None:
            return None
        grams = (
            value
            if isinstance(value, Decimal)
            else coerce_decimal(value, field="grams")
        )
        if grams == grams.to_integral_value():
            return int(grams)
        return float(grams)


class QuantityWireSchema(Schema):
    """New-interface amount-style quantity sub-object."""

    class Meta:
        unknown = EXCLUDE

    amount = DecimalAmountField(required=True)
    unit = fields.Str(required=True)

    @validates("unit")
    def _validate_unit(self, value: str, data_key: str | None = None) -> None:
        try:
            parse_unit(value)
        except QuantityError as exc:
            raise ValidationError(str(exc)) from exc


class _EntityEnvelope(Schema):
    """Common identity + explicit revocation envelope for both versions."""

    class Meta:
        unknown = EXCLUDE

    request_id = fields.Str(required=True, validate=_require_nonempty)
    warehouse_id = fields.Str(required=True, validate=_require_nonempty)
    device_id = fields.Str(required=True, validate=_require_nonempty)
    item_id = fields.Str(required=True, validate=_require_nonempty)
    metric = fields.Str(
        load_default="weight", validate=marshmallow_validate.Length(min=1)
    )
    revoke = fields.Bool(load_default=False)
    action = fields.Str(load_default=None, allow_none=True)


class OldRequestSchema(_EntityEnvelope):
    """Old v1 request: flat gram count.

    ``grams`` is intentionally not ``required``: a rollback/metadata envelope
    may omit it, and omission must mean "no measurement" rather than zero.
    An explicit ``null`` is accepted and interpreted by the gateway as an
    explicit clear when no ``revoke`` flag is present.
    """

    grams = DecimalAmountField(load_default=missing, allow_none=True)


class NewRequestSchema(_EntityEnvelope):
    """New v2 request: nested amount-style quantity with unit."""

    quantity = fields.Nested(QuantityWireSchema, load_default=missing, allow_none=True)


class QuantityOutSchema(Schema):
    """Dumped new-style quantity sub-object with exact string amount."""

    amount = fields.Decimal(as_string=True)
    unit = fields.Str()


class OldReportRowSchema(Schema):
    """A row of the real old-style report: one flat gram number per entity."""

    class Meta:
        unknown = EXCLUDE

    warehouse_id = fields.Str()
    device_id = fields.Str()
    item_id = fields.Str()
    metric = fields.Str()
    status = fields.Str()
    grams = GramsNumberField(allow_none=True)
    updated_at = fields.Str(allow_none=True)
    revoked_at = fields.Str(allow_none=True)


class NewLedgerRowSchema(Schema):
    """A row of the new ledger: amount-style quantity plus canonical audit grams."""

    class Meta:
        unknown = EXCLUDE

    warehouse_id = fields.Str()
    device_id = fields.Str()
    item_id = fields.Str()
    metric = fields.Str()
    status = fields.Str()
    quantity = fields.Nested(QuantityOutSchema, allow_none=True)
    canonical_grams = fields.Decimal(as_string=True, allow_none=True)
    canonical_source = fields.Str(allow_none=True)
    sources = fields.List(fields.Str())
    version = fields.Int()
    updated_at = fields.Str(allow_none=True)
    revoked_at = fields.Str(allow_none=True)


class ConflictEntryOutSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    source = fields.Str()
    interface = fields.Str()
    request_id = fields.Str()
    grams = fields.Str()
    quantity = fields.Raw()
    at = fields.Str()
    payload = fields.Raw()


class ConflictOutSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    id = fields.Str()
    warehouse_id = fields.Str()
    device_id = fields.Str()
    item_id = fields.Str()
    metric = fields.Str()
    at = fields.Str()
    status = fields.Str()
    entries = fields.List(fields.Nested(ConflictEntryOutSchema))
    resolution = fields.Raw(allow_none=True)


#: Reusable schema instances (marshmallow schemas are safe to reuse for load/dump).
old_request_schema = OldRequestSchema()
new_request_schema = NewRequestSchema()
old_report_row_schema = OldReportRowSchema()
new_ledger_row_schema = NewLedgerRowSchema()
conflict_schema = ConflictOutSchema()
conflict_entry_schema = ConflictEntryOutSchema()


_REVOKE_SIGNALS = frozenset({"revoke", "clear", "delete", "void"})


def is_explicit_revocation(data: dict[str, Any], raw: dict[str, Any]) -> bool:
    """Detect the current-turn explicit revocation signal."""
    if bool(data.get("revoke")):
        return True
    for key in ("action", "op"):
        signal = raw.get(key)
        if isinstance(signal, str) and signal.strip().lower() in _REVOKE_SIGNALS:
            return True
    return False


def detect_version(payload: dict[str, Any]) -> str:
    """Detect the wire generation from an untyped payload.

    An explicit ``api_version``/``version`` hint wins; otherwise the shape is
    used (``quantity`` sub-object -> v2, flat ``grams`` -> v1).
    """
    hint = payload.get("api_version") or payload.get("version")
    if isinstance(hint, str):
        normalized = hint.strip().lower()
        if normalized in {"v1", "1", "old", "legacy", "grams"}:
            return "v1"
        if normalized in {"v2", "2", "new", "quantity"}:
            return "v2"
    if "quantity" in payload:
        return "v2"
    if "grams" in payload or "weight_g" in payload:
        return "v1"
    raise ValidationError(
        "cannot detect API version: expected flat 'grams' (v1) or nested 'quantity' (v2)"
    )
