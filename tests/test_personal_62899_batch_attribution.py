"""Regression coverage for batch load error attribution and partial data.

Models the arrival-page repair scenario: a many-row page with a broken middle
row, two rows sharing an article number but representing different items, and
fields whose external input key (``data_key``) differs from the internal
storage key (``attribute``). Error receipts must keep the original row indices
and original input cells, while ``ValidationError.valid_data`` must contain
only the rows/fields that actually deserialized and passed field validators.
"""

import pytest

from marshmallow import Schema, ValidationError, fields, validates


class AttributeValidatesSchema(Schema):
    label = fields.String(attribute="label_value")

    @validates("label")
    def validate_label(self, value, **kwargs):
        raise ValidationError("invalid label")


def test_validates_with_attribute_strips_failed_value_single():
    with pytest.raises(ValidationError) as excinfo:
        AttributeValidatesSchema().load({"label": "foo"})

    exc = excinfo.value
    assert exc.messages == {"label": ["invalid label"]}
    assert exc.valid_data == {}


def test_validates_with_attribute_strips_failed_value_many():
    with pytest.raises(ValidationError) as excinfo:
        AttributeValidatesSchema(many=True).load([{"label": "foo"}, {"label": "bar"}])

    exc = excinfo.value
    assert exc.messages == {
        0: {"label": ["invalid label"]},
        1: {"label": ["invalid label"]},
    }
    assert exc.valid_data == [{}, {}]


class ArrivalRowSchema(Schema):
    order_no = fields.String(data_key="orderNo")
    article_no = fields.String(data_key="articleNo", attribute="article_code")
    slot = fields.Integer(data_key="slot", attribute="bin")
    qty = fields.Integer(data_key="qty")
    assignee = fields.String(data_key="assignee")

    @validates("qty")
    def validate_qty(self, value, data_key=None, **kwargs):
        assert data_key == "qty"
        if value <= 0:
            raise ValidationError("qty must be positive")


ARRIVAL_PAGE = [
    {
        "orderNo": "ORD-1",
        "articleNo": "SKU-X",
        "slot": 1,
        "qty": 10,
        "assignee": "A1",
    },
    {
        "orderNo": "ORD-1",
        "articleNo": "SKU-X",
        "slot": 2,
        "qty": -2,
        "assignee": "A2",
    },
    {
        "orderNo": "ORD-1",
        "articleNo": "SKU-Y",
        "slot": 3,
        "qty": 5,
        "assignee": "A1",
    },
    {
        "orderNo": "ORD-2",
        "articleNo": "SKU-X",
        "slot": 4,
        "qty": 7,
        "assignee": "A3",
    },
]

CORRECTED_PAGE = [
    {**row, "qty": 2} if row["slot"] == 2 else dict(row) for row in ARRIVAL_PAGE
]


def test_broken_middle_row_reports_original_index_and_cell():
    with pytest.raises(ValidationError) as excinfo:
        ArrivalRowSchema(many=True).load(ARRIVAL_PAGE)

    exc = excinfo.value
    assert exc.data is ARRIVAL_PAGE
    assert exc.messages == {1: {"qty": ["qty must be positive"]}}


def test_valid_data_is_position_aligned_and_excludes_failed_cell():
    with pytest.raises(ValidationError) as excinfo:
        ArrivalRowSchema(many=True).load(ARRIVAL_PAGE)

    assert excinfo.value.valid_data == [
        {
            "order_no": "ORD-1",
            "article_code": "SKU-X",
            "bin": 1,
            "qty": 10,
            "assignee": "A1",
        },
        {
            "order_no": "ORD-1",
            "article_code": "SKU-X",
            "bin": 2,
            "assignee": "A2",
        },
        {
            "order_no": "ORD-1",
            "article_code": "SKU-Y",
            "bin": 3,
            "qty": 5,
            "assignee": "A1",
        },
        {
            "order_no": "ORD-2",
            "article_code": "SKU-X",
            "bin": 4,
            "qty": 7,
            "assignee": "A3",
        },
    ]


def test_duplicate_article_numbers_do_not_replace_each_other():
    with pytest.raises(ValidationError) as excinfo:
        ArrivalRowSchema(many=True).load(ARRIVAL_PAGE)

    valid_data = excinfo.value.valid_data
    assert [row["bin"] for row in valid_data] == [1, 2, 3, 4]
    assert [row["article_code"] for row in valid_data] == [
        "SKU-X",
        "SKU-X",
        "SKU-Y",
        "SKU-X",
    ]
    assert valid_data[0] is not valid_data[1]


def test_corrected_resubmission_loads_every_row():
    schema = ArrivalRowSchema(many=True)
    assert schema.load(CORRECTED_PAGE) == [
        {
            "order_no": "ORD-1",
            "article_code": "SKU-X",
            "bin": 1,
            "qty": 10,
            "assignee": "A1",
        },
        {
            "order_no": "ORD-1",
            "article_code": "SKU-X",
            "bin": 2,
            "qty": 2,
            "assignee": "A2",
        },
        {
            "order_no": "ORD-1",
            "article_code": "SKU-Y",
            "bin": 3,
            "qty": 5,
            "assignee": "A1",
        },
        {
            "order_no": "ORD-2",
            "article_code": "SKU-X",
            "bin": 4,
            "qty": 7,
            "assignee": "A3",
        },
    ]
    # Re-submitting the same corrected page is idempotent.
    assert schema.load(CORRECTED_PAGE) == schema.load(CORRECTED_PAGE)


def test_schema_reuse_across_batches_does_not_leak_errors():
    schema = ArrivalRowSchema()

    with pytest.raises(ValidationError):
        schema.load(ARRIVAL_PAGE, many=True)

    good_batch = [
        {
            "orderNo": "ORD-9",
            "articleNo": "SKU-Z",
            "slot": 10,
            "qty": 1,
            "assignee": "A9",
        }
    ]
    assert schema.load(good_batch, many=True) == [
        {
            "order_no": "ORD-9",
            "article_code": "SKU-Z",
            "bin": 10,
            "qty": 1,
            "assignee": "A9",
        }
    ]
