"""Tests for bounded load diagnostics."""

import tracemalloc

import pytest

from marshmallow import (
    Diagnostics,
    Schema,
    ValidationError,
    fields,
    pre_load,
    validates,
    validates_schema,
)
from marshmallow.diagnostics import (
    STAGE_PRE_LOAD_COLLECTION,
    STAGE_PRE_LOAD_ITEM,
    STAGE_VALIDATES_SCHEMA_ITEM,
)


def _row_schema(*, reverse=False):
    class RowSchema(Schema):
        line = fields.Int()
        part = fields.Str()
        area = fields.Str()

        if reverse:

            @pre_load(pass_collection=True)
            def reverse_rows(self, data, many, **kwargs):
                return list(reversed(data))

        @validates_schema(skip_on_field_errors=False)
        def validate_row(self, data, many, **kwargs):
            if data.get("area") == "BAD":
                raise ValidationError("Invalid area code.", field_name="area")

    return RowSchema


def test_report_separates_stages_and_original_slots():
    schema = _row_schema(reverse=True)()
    diagnostics = Diagnostics(page_order="page-7", rule_generation="rules/3")
    page = [
        {"line": 9, "part": "A", "area": "OK"},
        {"line": 9, "part": "B", "area": "BAD"},
    ]
    with pytest.raises(ValidationError):
        schema.load(page, many=True, diagnostics=diagnostics)

    report = diagnostics.report
    assert report.status == "validation_error"
    # Input row 1 was moved to current position 0 by pre_load.
    record = report.records[0]
    assert record.stage == STAGE_VALIDATES_SCHEMA_ITEM
    assert record.message == "Invalid area code."
    assert record.field == "area"
    assert record.original_slot == 1
    assert record.current_slot == 0
    assert record.page_order == "page-7"
    assert record.rule_generation == "rules/3"
    assert record.order_id is not None
    assert report.missing_evidence() == []
    # The reorder itself is recorded in order history, not as an error.
    assert report.order_history


def test_identical_message_from_pre_load_and_schema_rule_is_not_conflated():
    class HeaderSchema(Schema):
        line = fields.Int()
        area = fields.Str()

        @pre_load(pass_collection=True)
        def check_header(self, data, many, **kwargs):
            if any(row.get("area") == "BAD" for row in data):
                raise ValidationError("Invalid area code.")

        @validates_schema(skip_on_field_errors=False)
        def whole_page_rule(self, data, many, **kwargs):
            raise ValidationError("Invalid area code.")

    diagnostics = Diagnostics(page_order="page-1", rule_generation="rules/1")
    with pytest.raises(ValidationError):
        HeaderSchema(many=True).load(
            [{"line": 1, "area": "BAD"}], diagnostics=diagnostics
        )

    report = diagnostics.report
    assert report.status == "validation_error"
    assert len(report.records) == 1
    assert report.records[0].stage == STAGE_PRE_LOAD_COLLECTION


def test_per_item_pre_load_error_keeps_original_slot():
    class RowSchema(Schema):
        line = fields.Int()
        area = fields.Str()

        @pre_load
        def check(self, data, **kwargs):
            if data["area"] == "BAD":
                raise ValidationError("Invalid area code.")
            return data

    diagnostics = Diagnostics(page_order="page-2")
    with pytest.raises(ValidationError) as excinfo:
        RowSchema(many=True).load(
            [{"line": 1, "area": "OK"}, {"line": 2, "area": "BAD"}],
            diagnostics=diagnostics,
        )

    assert excinfo.value.messages == {1: {"_schema": ["Invalid area code."]}}
    record = diagnostics.report.records[0]
    assert record.stage == STAGE_PRE_LOAD_ITEM
    assert record.original_slot == 1
    assert record.current_slot == 1


def test_write_receipts_distinguish_accepted_and_dropped_fields():
    class RowSchema(Schema):
        line = fields.Int()

        @validates("line")
        def validate_line(self, value, **kwargs):
            if value == 1:
                raise ValidationError("Invalid area code.")

    diagnostics = Diagnostics(page_order="page-3", capture_all_writes=True)
    with pytest.raises(ValidationError):
        RowSchema(many=True).load([{"line": 1}, {"line": 2}], diagnostics=diagnostics)

    report = diagnostics.report
    # Every row deserialized its field successfully, so both rows have an
    # "accept" receipt.  Slot 0's validated field was then dropped, which is
    # a separate receipt and means it must not be treated as banked.
    accepted = {write.slot for write in report.writes if write.action == "accept"}
    dropped = {write.slot for write in report.writes if write.action == "drop"}
    assert accepted == {0, 1}
    assert dropped == {0}
    accepted_for_zero = [
        write for write in report.writes if write.slot == 0 and write.action == "accept"
    ]
    assert accepted_for_zero[0].receipt != next(
        write.receipt
        for write in report.writes
        if write.slot == 0 and write.action == "drop"
    )


def test_replay_skips_successful_rules_but_rechecks_rejections():
    calls = {"count": 0}

    class RowSchema(Schema):
        area = fields.Str()

        @validates("area")
        def validate_area(self, value, **kwargs):
            calls["count"] += 1
            if value != "/1":
                raise ValidationError("Invalid area code.")

    rows = [{"area": "/1"} for _ in range(100_000)]
    diagnostics = Diagnostics(page_order="page-1", rule_generation="rules/1")
    schema = RowSchema(many=True)
    schema.load(rows, diagnostics=diagnostics)
    assert calls["count"] == 100_000
    assert diagnostics.report.memory_used_bytes < 64 * 1024 * 1024

    replay_diagnostics = Diagnostics(
        page_order="page-1",
        rule_generation="rules/1",
        rule_cache=diagnostics.report.rule_cache,
        replay=True,
        replay_of=diagnostics.report.run_id,
    )
    calls["count"] = 0
    schema.load(rows, diagnostics=replay_diagnostics)
    # Every row's successful rule result is reused; the external rule is not
    # called again for any row.
    assert calls["count"] == 0
    assert replay_diagnostics.report.cache_hits == 100_000
    assert replay_diagnostics.report.rules_invoked == 0


def test_diagnostics_respect_memory_budget_and_report_truncation():
    budget = 2 * 1024 * 1024

    class RowSchema(Schema):
        line = fields.Int()
        part = fields.Str()
        area = fields.Str()

        @validates_schema(skip_on_field_errors=False)
        def validate_row(self, data, many, **kwargs):
            if data.get("area") == "BAD":
                raise ValidationError("Invalid area code.", field_name="area")

    diagnostics = Diagnostics(
        page_order="page-4",
        max_memory_bytes=budget,
        capture_all_writes=True,
    )
    rows = [{"line": 1, "part": "P", "area": "OK"} for _ in range(20_000)]
    rows[10_000]["area"] = "BAD"
    with pytest.raises(ValidationError):
        RowSchema(many=True).load(rows, diagnostics=diagnostics)

    report = diagnostics.report
    assert report.memory_used_bytes <= budget
    assert report.truncated is True
    assert "write_receipt_budget" in report.missing_evidence()
    # Errors themselves are retained so the incident remains locatable.
    assert report.affected_rows() == [10_000]


def test_unresolvable_original_slot_is_reported_as_missing_evidence():
    class RowSchema(Schema):
        line = fields.Int()

        @pre_load(pass_collection=True)
        def rebuild(self, data, many, **kwargs):
            # New objects with no identity link to the input rows.
            return [dict(row) for row in data]

        @validates_schema(skip_on_field_errors=False)
        def validate_row(self, data, many, **kwargs):
            if data.get("line") == 2:
                raise ValidationError("Invalid area code.")

    diagnostics = Diagnostics(page_order="page-5")
    with pytest.raises(ValidationError):
        RowSchema(many=True).load([{"line": 1}, {"line": 2}], diagnostics=diagnostics)

    report = diagnostics.report
    record = report.records[0]
    assert record.original_slot is None
    assert "original_slot" in record.missing_evidence
    assert "original_slot" in report.missing_evidence()


def test_report_groups_do_not_merge_runs():
    class RowSchema(Schema):
        line = fields.Int()

        @validates_schema(skip_on_field_errors=False)
        def validate_row(self, data, many, **kwargs):
            raise ValidationError("Invalid area code.")

    diagnostics = Diagnostics(page_order="page-1", rule_generation="rules/1")
    with pytest.raises(ValidationError):
        RowSchema(many=True).load([{"line": 1}], diagnostics=diagnostics)
    with pytest.raises(ValidationError):
        RowSchema(many=True).load([{"line": 1}], diagnostics=diagnostics)

    first, second = diagnostics.reports
    assert first.run_id != second.run_id
    grouped = list(first.groups().keys()) + list(second.groups().keys())
    assert len(grouped) == 2


def test_tracemalloc_bounded_for_100k_rows():
    class RowSchema(Schema):
        line = fields.Int()

    tracemalloc.start()
    diagnostics = Diagnostics(page_order="page-6")
    rows = [{"line": 1} for _ in range(100_000)]
    RowSchema(many=True).load(rows, diagnostics=diagnostics)
    current, _peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert current < 64 * 1024 * 1024


def test_public_replay_returns_outcome_and_reuses_cache():
    diagnostic_calls = {"count": 0}

    class RowSchema(Schema):
        area = fields.Str()

        @validates("area")
        def validate_area(self, value, **kwargs):
            diagnostic_calls["count"] += 1
            if value != "/1":
                raise ValidationError("Invalid area code.")

    rows = [{"area": "/1"} for _ in range(50)]
    diagnostics = Diagnostics(page_order="page-8", rule_generation="rules/1")
    schema = RowSchema(many=True)
    schema.load(rows, diagnostics=diagnostics)
    diagnostic_calls["count"] = 0

    outcome = diagnostics.report.replay(schema, rows)
    assert outcome.succeeded is True
    assert outcome.forced_slots == frozenset()
    assert diagnostic_calls["count"] == 0
    assert outcome.report.cache_hits == 50
