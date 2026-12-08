"""Marshmallow schemas for the external order partial-update scenario.

The same :class:`LineItemSchema` declaration is shared by two list fields
(``items`` and ``gift_items``).  The update engine never mutates these
declarations, so approving a cell in one list can never relax the
requiredness of the shared declaration used by another list or another
order.
"""

from __future__ import annotations

from marshmallow import Schema, fields, validate

#: Number of fixed slots understood by the legacy flat-dotted client.
LEGACY_SLOT_COUNT = 4

LEGACY_CELLS = ("sku", "qty", "unit_price")


class LineItemSchema(Schema):
    """One order line cell group (an array slot of ``items``)."""

    sku = fields.Str(required=True, validate=validate.Length(min=1, max=64))
    qty = fields.Int(required=True, validate=validate.Range(min=1, max=10_000))
    unit_price = fields.Decimal(
        required=True, places=2, as_string=True, validate=validate.Range(min=0)
    )
    note = fields.Str(
        allow_none=True, load_default=None, validate=validate.Length(max=200)
    )


class OrderSchema(Schema):
    """Canonical external order representation used by the v2 protocol."""

    order_id = fields.Str(required=True, validate=validate.Length(min=1, max=64))
    customer = fields.Str(required=True, validate=validate.Length(min=1, max=120))
    items = fields.List(fields.Nested(LineItemSchema()), required=True)
    tags = fields.List(fields.Str(validate=validate.Length(max=40)), load_default=list)
    #: A second list sharing the exact same LineItemSchema declaration.
    gift_items = fields.List(fields.Nested(LineItemSchema()), load_default=list)


def build_legacy_fields() -> dict[str, fields.Field]:
    """Flat fields whose external names are the old dotted literals."""
    legacy_fields: dict[str, fields.Field] = {}
    for slot in range(LEGACY_SLOT_COUNT):
        legacy_fields[f"slot_{slot}_sku"] = fields.Str(
            data_key=f"items.{slot}.sku",
            validate=validate.Length(min=1, max=64),
        )
        legacy_fields[f"slot_{slot}_qty"] = fields.Int(
            data_key=f"items.{slot}.qty",
            validate=validate.Range(min=1, max=10_000),
        )
        legacy_fields[f"slot_{slot}_unit_price"] = fields.Decimal(
            data_key=f"items.{slot}.unit_price",
            places=2,
            as_string=True,
            validate=validate.Range(min=0),
        )
    for index in range(LEGACY_SLOT_COUNT):
        legacy_fields[f"tag_{index}"] = fields.Str(data_key=f"tags.{index}")
    return legacy_fields


class LegacyOrderPatchSchema(Schema):
    """Old-client patch schema.

    Each dotted wire appearance is one literal external field name (the dot
    is part of the field's ``data_key``).  The old client has always addressed
    fixed flat slots rather than nested arrays.
    """

    customer = fields.Str(validate=validate.Length(min=1, max=120))

    class Meta:
        unknown = "raise"
        include = build_legacy_fields()


def seed_orders() -> dict[str, dict]:
    """Canonical persisted seed orders (already JSON-safe external form)."""
    return {
        "ORD-A": {
            "order_id": "ORD-A",
            "customer": "Acme Traders",
            "items": [
                {"sku": "SKU-A0", "qty": 2, "unit_price": "10.00", "note": "first"},
                {"sku": "SKU-A1", "qty": 1, "unit_price": "5.50", "note": None},
                {"sku": "SKU-A2", "qty": 7, "unit_price": "1.25", "note": "bulk"},
            ],
            "tags": ["vip", "express"],
            "gift_items": [],
        },
        "ORD-B": {
            "order_id": "ORD-B",
            "customer": "Beta Supplies",
            "items": [
                {"sku": "SKU-B0", "qty": 4, "unit_price": "20.00", "note": None},
                {"sku": "SKU-B1", "qty": 3, "unit_price": "2.50", "note": None},
            ],
            "tags": ["new"],
            "gift_items": [],
        },
        "ORD-C": {
            "order_id": "ORD-C",
            "customer": "Gamma Old Clients",
            "items": [
                {"sku": "SKU-C0", "qty": 1, "unit_price": "99.99", "note": "legacy"},
                {"sku": "SKU-C1", "qty": 2, "unit_price": "0.99", "note": None},
            ],
            "tags": ["legacy"],
            "gift_items": [],
        },
    }
