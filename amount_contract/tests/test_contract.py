from __future__ import annotations

import json
from pathlib import Path

import pytest

from amount_contract.contract import (
    LEGACY_ROW_VERSION,
    Disposition,
    evaluate_source,
    invariant_violations,
    parse_amount,
    parse_payload,
    prepare_correction,
)
from amount_contract.rows import RowSpec, build_staging_row


def current_row(**overrides):
    row = {
        "message_id": "a",
        "amount_minor": 10_000,
        "currency_code": "CNY",
        "row_version": LEGACY_ROW_VERSION,
        "source_row_version": LEGACY_ROW_VERSION,
        "superseded_amount_minor": None,
        "superseded_currency": None,
    }
    row.update(overrides)
    return row


def test_same_value_across_generations_is_accepted_once():
    old = evaluate_source(
        {
            "message_id": "m",
            "amount_minor": 12345,
            "amount_decimal": "123.45",
            "currency_code": "CNY",
            "row_version": 1,
            "amount_origin": "native",
            "native_value": "123.45",
            "native_unit": "CNY",
            "native_evidence": "receipt",
        },
        transport_generation="old",
    )
    new = evaluate_source(
        {
            "message_id": "m",
            "amount_minor": 12345,
            "amount_decimal": "123.45",
            "currency_code": "CNY",
            "row_version": 2,
            "amount_origin": "native",
            "native_value": "123.45",
            "native_unit": "CNY",
            "native_evidence": "receipt",
        },
        transport_generation="new",
    )
    assert old.accepted and new.accepted
    assert old.row["amount_minor"] == new.row["amount_minor"]
    assert old.row["currency_code"] == new.row["currency_code"]
    assert old.row["row_version"] == new.row["row_version"]
    assert old.row["source_row_version"] != new.row["source_row_version"]


def test_absence_and_explicit_null_are_distinct():
    absent = evaluate_source({"message_id": "a", "row_version": 2}, transport_generation="new")
    explicit_null = evaluate_source(
        {"message_id": "a", "amount_minor": None, "row_version": 2},
        transport_generation="new",
    )
    assert absent.reason == "amount_missing"
    assert explicit_null.reason == "amount_null"
    assert absent.disposition is Disposition.REJECTED
    assert explicit_null.disposition is Disposition.REJECTED
    assert absent.reason != explicit_null.reason


def test_legacy_nulls_are_held_for_review_not_rounded():
    evaluation = evaluate_source(
        {"message_id": "a", "amount_minor": None, "currency_code": "CNY", "row_version": 1}
    )
    assert evaluation.disposition is Disposition.REVIEW
    assert evaluation.reason == "amount_null"


def test_over_precision_is_rejected_without_rounding():
    parsed = parse_amount(
        {"amount_minor": 100, "amount_decimal": "1.001"}
    )
    assert parsed.error == "amount decimal is malformed or over-precise"
    assert parsed.value is None


def test_merged_row_catches_lone_valid_currency_change():
    evaluation = prepare_correction(
        {"currency_code": "USD"},
        current_row(),
        expected_row_version=LEGACY_ROW_VERSION,
        operator="op",
    )
    assert evaluation.disposition is Disposition.REJECTED
    assert evaluation.reason == "whole_row"
    assert "ck_amount_contract_currency" in evaluation.whole_row_violations


def test_explicit_null_superseded_cannot_be_hidden():
    evaluation = prepare_correction(
        {"amount_minor": 10_200, "superseded_amount_minor": None},
        current_row(),
        expected_row_version=LEGACY_ROW_VERSION,
        operator="op",
    )
    assert evaluation.disposition is Disposition.REJECTED
    assert "ck_amount_contract_superseded_pair" in evaluation.whole_row_violations


def test_stale_expected_version_is_rejected():
    evaluation = prepare_correction(
        {"amount_minor": 10_100},
        current_row(row_version=2, superseded_amount_minor=10_000, superseded_currency="CNY"),
        expected_row_version=1,
        operator="op",
    )
    assert evaluation.reason == "stale_expected_version"


def test_correction_audit_keeps_signed_original():
    evaluation = prepare_correction(
        {"amount_minor": 10_100},
        current_row(),
        expected_row_version=1,
        operator="op",
    )
    assert evaluation.accepted
    assert evaluation.row["superseded_amount_minor"] == 10_000
    assert evaluation.row["row_version"] == 2


def test_payload_json_rejects_non_objects():
    payload, error = parse_payload("[1,2]")
    assert payload is None and error and "object" in error


def test_staging_row_keeps_presence_markers():
    row = build_staging_row(
        RowSpec(message_id="m", amount_minor=None, amount_carriers="minor"),
        generation="old",
    )
    assert row["amount_minor"] is None
    assert row["amount_carriers"] == "minor"
    row = build_staging_row(
        RowSpec(message_id="n", amount_carriers=""),
        generation="old",
    )
    assert row["amount_minor"] is None
    assert row["amount_carriers"] == ""
    assert row["currency_present"] == 1
