"""Reusable acceptance plane for the amount warehouse.

This module is deliberately independent of pytest.  The CLI, the migration
tests, and the large-volume check all exercise the same functions, so a
result reported by one entry point is reproducible through the others.
"""

from __future__ import annotations

from amount_contract.contract import (
    AMOUNT_SCALE,
    CURRENT_ROW_VERSION,
    LEGACY_ROW_VERSION,
    Disposition,
    Evaluation,
    Presence,
    RunReport,
    evaluate_source,
    invariant_violations,
    parse_amount,
    parse_amount_decimal,
    parse_amount_minor,
    parse_currency,
    parse_native_credential,
    parse_payload,
    parse_row_version,
    prepare_correction,
    source_mapping_from_staging,
)
from amount_contract.audit import verify_history
from amount_contract.rows import (
    RowSpec,
    build_correction_patch,
    build_staging_row,
    dataset_checksum,
    generate_large_dataset,
)

__all__ = [
    "AMOUNT_SCALE",
    "CURRENT_ROW_VERSION",
    "Disposition",
    "Evaluation",
    "LEGACY_ROW_VERSION",
    "Presence",
    "RowSpec",
    "RunReport",
    "build_correction_patch",
    "build_staging_row",
    "dataset_checksum",
    "evaluate_source",
    "generate_large_dataset",
    "invariant_violations",
    "parse_amount",
    "parse_amount_decimal",
    "parse_amount_minor",
    "parse_currency",
    "parse_native_credential",
    "parse_payload",
    "parse_row_version",
    "prepare_correction",
    "source_mapping_from_staging",
    "verify_history",
]
