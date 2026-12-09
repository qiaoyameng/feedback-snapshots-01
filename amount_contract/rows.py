"""Deterministic source rows for acceptance and large-volume checks."""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from amount_contract.contract import LEGACY_ROW_VERSION


@dataclass(frozen=True)
class RowSpec:
    message_id: str
    amount_minor: int | None = 0
    amount_text: str | None = None
    currency: str | None = "CNY"
    currency_state: str = "value"
    row_version: int | None = LEGACY_ROW_VERSION
    row_version_state: str = "value"
    amount_carriers: str = "minor"
    amount_origin: str | None = "native"
    native_value: str | None = None
    native_unit: str | None = "CNY"
    native_evidence: str | None = "native-receipt"
    native_carriers: str = ""


def _decimal_text(minor: int | None) -> str | None:
    if minor is None:
        return None
    sign = "-" if minor < 0 else ""
    absolute = abs(minor)
    return f"{sign}{absolute // 100}.{absolute % 100:02d}"


def _tokens(value: str) -> list[str]:
    selected = {part.strip() for part in value.split(",") if part.strip()}
    order = ("minor", "decimal")
    return [token for token in order if token in selected]


def _native_tokens(value: str) -> list[str]:
    selected = {part.strip() for part in value.split(",") if part.strip()}
    order = ("origin", "value", "unit", "evidence")
    return [token for token in order if token in selected]


def build_staging_row(spec: RowSpec, *, generation: str) -> dict[str, Any]:
    amount_tokens = _tokens(spec.amount_carriers)
    native_tokens = _native_tokens(spec.native_carriers)
    currency_column = "currency" if generation == "old" else "currency_code"
    native_columns = {
        "origin": "amount_origin",
        "value": "native_amount" if generation == "old" else "native_value",
        "unit": "native_currency" if generation == "old" else "native_unit",
        "evidence": (
            "native_credential" if generation == "old" else "native_evidence"
        ),
    }
    none_if_absent = spec.currency_state == "absent"
    native_values = {
        "origin": spec.amount_origin,
        "value": spec.native_value,
        "unit": spec.native_unit,
        "evidence": spec.native_evidence,
    }
    if "value" in native_tokens and spec.native_value is None:
        native_values["value"] = _decimal_text(spec.amount_minor)

    row: dict[str, Any] = {
        "message_id": spec.message_id,
        "amount_carriers": ",".join(amount_tokens),
        "native_carriers": ",".join(native_tokens),
        "currency_present": 1 if spec.currency_state != "absent" else 0,
        "row_version_present": 1 if spec.row_version_state != "absent" else 0,
        "amount_origin": (
            native_values["origin"] if "origin" in native_tokens else None
        ),
    }
    row["amount_minor"] = (
        str(spec.amount_minor)
        if spec.amount_minor is not None and "minor" in amount_tokens
        else None
    )
    decimal_text = (
        spec.amount_text
        if spec.amount_text is not None
        else _decimal_text(spec.amount_minor)
    )
    if generation == "old":
        row["amount_text"] = decimal_text if "decimal" in amount_tokens else None
    else:
        row["amount_decimal"] = decimal_text if "decimal" in amount_tokens else None
    row[currency_column] = (
        spec.currency if not none_if_absent else None
    )
    if spec.currency_state == "null":
        row[currency_column] = None
    row["row_version"] = (
        None
        if spec.row_version_state == "absent"
        else spec.row_version
    )
    if spec.row_version_state == "null":
        row["row_version"] = None
    for token in native_tokens:
        row[native_columns[token]] = native_values[token]
    return row


def build_correction_patch(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        key: spec[key] for key in spec if key not in {"expected", "message_id"}
    }


def generate_large_dataset(
    count: int = 100_000,
    corrections: int = 317,
    seed: int = 20261209,
) -> tuple[list[RowSpec], list[dict[str, Any]]]:
    """Create an uncorrected corpus plus a sparse set of corrections.

    Every correction supplies syntactically valid fields.  Some are valid as
    whole rows, some are unchanged no-ops, and some individually pass while
    the merged row crosses the contract envelope.
    """

    rng = random.Random(seed)
    corrections = min(corrections, count)
    rows: list[RowSpec] = []
    for index in range(count):
        amount = rng.randrange(0, 5_000_000)
        rows.append(
            RowSpec(
                message_id=f"m-{index:07d}",
                amount_minor=amount,
                native_value=_decimal_text(amount),
                native_carriers="origin,value,unit,evidence",
            )
        )

    correction_data: list[dict[str, Any]] = []
    corrected_ids = {f"m-{index:07d}" for index in range(count - corrections, count)}
    for offset, index in enumerate(range(count - corrections, count)):
        message_id = f"m-{index:07d}"
        original = rows[index].amount_minor
        assert original is not None
        if offset % 4 == 0:
            new_amount = original
            expected = "noop"
        elif offset % 4 == 1:
            new_amount = original + 1
            expected = "accepted"
        elif offset % 4 == 2:
            new_amount = 1_000_000_000_000
            expected = "outside_envelope"
        else:
            new_amount = original - 1
            expected = "negative_or_accepted"
        correction_data.append(
            {
                "correction_id": f"c-{offset:04d}",
                "message_id": message_id,
                "expected_row_version": LEGACY_ROW_VERSION,
                "payload": {
                    "amount_minor": new_amount,
                    "amount_decimal": _decimal_text(new_amount),
                },
                "expected": expected,
            }
        )
    return rows, correction_data


def dataset_checksum(rows: list[RowSpec]) -> str:
    digest = hashlib.sha256()
    for row in rows:
        digest.update(
            json.dumps(
                {
                    "message_id": row.message_id,
                    "amount_minor": row.amount_minor,
                    "row_version": row.row_version,
                    "amount_carriers": row.amount_carriers,
                },
                sort_keys=True,
            ).encode()
        )
    return digest.hexdigest()
