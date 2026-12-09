"""Acceptance checks shared by the CLI and the test suite."""

from __future__ import annotations

from typing import Any


def assert_seed_acceptance(result: dict[str, Any]) -> None:
    old = result["old_ingest"]
    new = result["new_ingest"]
    assert old["accepted"] == 7
    assert old["review"] == 4
    assert old["rejected"] == 2
    assert new["accepted"] == 1
    assert new["review"] == 0
    assert new["rejected"] == 6

    corrections = result["corrections"]
    assert corrections["accepted"]["disposition"] == "accepted"
    assert corrections["accepted"]["reason"] == "corrected"
    assert corrections["currency_violation"]["disposition"] == "rejected"
    assert corrections["currency_violation"]["whole_row_violations"] == [
        "ck_amount_contract_currency"
    ]
    assert corrections["null_superseded"]["whole_row_violations"] == [
        "ck_amount_contract_superseded_pair"
    ]
    assert corrections["envelope_violation"]["disposition"] == "rejected"
    assert corrections["envelope_violation"]["whole_row_violations"] == [
        "ck_amount_contract_envelope"
    ]
    assert corrections["noop"]["reason"] == "noop_correction"
    assert corrections["stale"]["reason"] == "stale_expected_version"

    assert result["mixed_epoch_supplement"]["reason"] == "supplement_agrees"
    assert result["mixed_row"]["amount_minor"] == 20_000
    assert result["mixed_row"]["row_version"] == 1
    assert result["mixed_row"]["source_row_version"] == 2
    assert result["agreeing_supplement"]["reason"] == "supplement_agrees"
    assert result["conflicting_supplement"]["disposition"] == "review"
    assert result["conflicting_supplement"]["reason"] == "mixed_epoch_conflict"

    corrected = result["corrected_row"]
    assert corrected["amount_minor"] == 10_100
    assert corrected["row_version"] == 2
    assert corrected["superseded_amount_minor"] == 10_000
    assert result["sibling_row"]["amount_minor"] == 10_000
    assert result["sibling_row"]["row_version"] == 1

    history = result["history"]
    assert history["signed_original"]["amount_minor"] == 10_000
    assert history["signed_original"]["currency_code"] == "CNY"
    assert history["source_backup"] is not None

    downgrade = result["downgrade"]
    assert downgrade["contract_present"] is False
    assert downgrade["archived_signed_value"] is not None


def assert_large_acceptance(
    result: dict[str, Any],
    *,
    expected_rows: int = 100_000,
    expected_local_rows: int = 317,
) -> None:
    assert result["source_rows"] == expected_rows
    assert result["full_import"]["rows_read"] == expected_rows
    local = result["local_revalidation"]
    assert local["source_rows_read"] == expected_local_rows
    assert local["contract_rows_read"] == expected_local_rows
    assert local["rows_read"] == expected_local_rows * 2
    assert local["below_one_fifth"] is True
    assert local["refreshed_rows_read"] == expected_local_rows
    assert local["full_scan_statements"] == []
    assert local["contract_rows_before"] == expected_rows
    assert local["contract_rows_after"] == expected_rows
    corrections = result["corrections"]
    assert corrections["review"] == 0
    assert corrections["rejected_do_not_change_neighbours"] is True
    assert corrections["rejected_neighbours_unchanged"] is True
    assert result["signed_history"]["signed_original"]["amount_minor"] > 0
    if expected_rows == 100_000:
        assert corrections["accepted"] == 158
        assert corrections["rejected"] == 159


__all__ = ["assert_large_acceptance", "assert_seed_acceptance"]
