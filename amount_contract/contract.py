from __future__ import annotations

import decimal
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

LEGACY_ROW_VERSION = 1
CURRENT_ROW_VERSION = 2
AMOUNT_SCALE = 2
MAX_AMOUNT_MINOR = 1_000_000_000_000

_DECIMAL_RE = re.compile(r"^-?\d+(?:\.\d{1,2})?$")
_INTEGER_RE = re.compile(r"^-?\d+$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class Disposition(str, Enum):
    ACCEPTED = "accepted"
    REVIEW = "review"
    REJECTED = "rejected"


class Presence(str, Enum):
    ABSENT = "absent"
    NULL = "null"
    VALUE = "value"


@dataclass(frozen=True)
class ParsedField:
    presence: Presence
    value: Any = None
    raw: Any = None
    error: str | None = None

    @property
    def is_clean(self) -> bool:
        return self.error is None


@dataclass
class Evaluation:
    disposition: Disposition
    reason: str
    detail: str
    row: dict[str, Any] | None = None
    field_errors: list[str] = field(default_factory=list)
    whole_row_violations: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return self.disposition is Disposition.ACCEPTED

    def as_dict(self) -> dict[str, Any]:
        return {
            "disposition": self.disposition.value,
            "reason": self.reason,
            "detail": self.detail,
            "field_errors": self.field_errors,
            "whole_row_violations": self.whole_row_violations,
        }


@dataclass
class RunReport:
    accepted: int = 0
    review: int = 0
    rejected: int = 0
    rows_read: int = 0
    contract_rows_read: int = 0
    decisions: list[dict[str, Any]] = field(default_factory=list)

    def add(self, message_id: str, evaluation: Evaluation, **extra: Any) -> None:
        bucket = getattr(self, evaluation.disposition.value) + 1
        setattr(self, evaluation.disposition.value, bucket)
        item = {
            "message_id": message_id,
            **evaluation.as_dict(),
            **extra,
        }
        self.decisions.append(item)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "review": self.review,
            "rejected": self.rejected,
            "rows_read": self.rows_read,
            "contract_rows_read": self.contract_rows_read,
            "decisions": self.decisions,
        }


def _presence_from(raw: Any) -> Presence:
    return Presence.ABSENT if raw is None else Presence.VALUE


def parse_amount_minor(carrier: Mapping[str, Any]) -> ParsedField:
    if "amount_minor" not in carrier:
        return ParsedField(Presence.ABSENT)
    raw = carrier["amount_minor"]
    if raw is None:
        return ParsedField(Presence.NULL, raw=raw)
    if isinstance(raw, bool):
        return ParsedField(Presence.VALUE, raw=raw, error="amount minor is boolean")
    if isinstance(raw, int):
        return ParsedField(Presence.VALUE, value=raw, raw=raw)
    if isinstance(raw, str):
        if raw != raw.strip() or not _INTEGER_RE.fullmatch(raw):
            return ParsedField(
                Presence.VALUE, raw=raw, error="amount minor is malformed"
            )
        return ParsedField(Presence.VALUE, value=int(raw), raw=raw)
    return ParsedField(
        Presence.VALUE, raw=raw, error="amount minor has unsupported type"
    )


def parse_amount_decimal(carrier: Mapping[str, Any]) -> ParsedField:
    if "amount_decimal" not in carrier:
        return ParsedField(Presence.ABSENT)
    raw = carrier["amount_decimal"]
    if raw is None:
        return ParsedField(Presence.NULL, raw=raw)
    if not isinstance(raw, str):
        return ParsedField(
            Presence.VALUE, raw=raw, error="amount decimal is not text"
        )
    if raw != raw.strip() or not _DECIMAL_RE.fullmatch(raw):
        return ParsedField(
            Presence.VALUE,
            raw=raw,
            error="amount decimal is malformed or over-precise",
        )
    amount = decimal.Decimal(raw)
    minor = amount.scaleb(AMOUNT_SCALE)
    if minor != minor.to_integral_value():
        return ParsedField(
            Presence.VALUE, raw=raw, error="amount is not exactly representable"
        )
    return ParsedField(Presence.VALUE, value=int(minor), raw=raw)


def parse_amount(carrier: Mapping[str, Any]) -> ParsedField:
    minor = parse_amount_minor(carrier)
    decimal_value = parse_amount_decimal(carrier)
    present = [p for p in (minor, decimal_value) if p.presence is not Presence.ABSENT]
    if not present:
        return ParsedField(Presence.ABSENT)
    if any(p.error for p in present):
        return next(p for p in present if p.error)
    if any(p.presence is Presence.NULL for p in present):
        if any(p.presence is Presence.VALUE for p in present):
            return ParsedField(
                Presence.VALUE,
                error="amount carriers mix NULL and a value",
            )
        return ParsedField(Presence.NULL)
    if len(present) > 1 and present[0].value != present[1].value:
        return ParsedField(
            Presence.VALUE,
            error="amount carriers disagree after exact conversion",
        )
    return ParsedField(Presence.VALUE, value=present[0].value)


def parse_currency(carrier: Mapping[str, Any]) -> ParsedField:
    if "currency_code" not in carrier:
        return ParsedField(Presence.ABSENT)
    raw = carrier["currency_code"]
    if raw is None:
        return ParsedField(Presence.NULL, raw=raw)
    if not isinstance(raw, str) or not _CURRENCY_RE.fullmatch(raw):
        return ParsedField(
            Presence.VALUE, raw=raw, error="currency is not a three-letter code"
        )
    return ParsedField(Presence.VALUE, value=raw, raw=raw)


def parse_row_version(carrier: Mapping[str, Any]) -> ParsedField:
    if "row_version" not in carrier:
        return ParsedField(Presence.ABSENT)
    raw = carrier["row_version"]
    if raw is None:
        return ParsedField(Presence.NULL, raw=raw)
    if isinstance(raw, bool):
        return ParsedField(
            Presence.VALUE, raw=raw, error="row version is boolean"
        )
    if isinstance(raw, int):
        return ParsedField(Presence.VALUE, value=raw, raw=raw)
    if isinstance(raw, str):
        if raw != raw.strip() or not _INTEGER_RE.fullmatch(raw):
            return ParsedField(
                Presence.VALUE, raw=raw, error="row version is malformed"
            )
        return ParsedField(Presence.VALUE, value=int(raw), raw=raw)
    return ParsedField(
        Presence.VALUE, raw=raw, error="row version has unsupported type"
    )


def parse_native_credential(
    carrier: Mapping[str, Any],
) -> tuple[ParsedField, ParsedField, str | None]:
    fields = {
        "amount_origin",
        "native_value",
        "native_unit",
        "native_evidence",
    }
    supplied = {name for name in fields if name in carrier}
    if not supplied:
        return ParsedField(Presence.ABSENT), ParsedField(Presence.ABSENT), None
    if supplied != fields:
        missing = ", ".join(sorted(fields - supplied))
        return ParsedField(Presence.VALUE), ParsedField(Presence.VALUE), (
            "native credential is incomplete; missing " + missing
        )
    origin = carrier["amount_origin"]
    value = carrier["native_value"]
    unit = carrier["native_unit"]
    evidence = carrier["native_evidence"]
    if any(item is None for item in (origin, value, unit, evidence)):
        return ParsedField(Presence.VALUE), ParsedField(Presence.VALUE), (
            "native credential contains an explicit NULL"
        )
    if not isinstance(origin, str) or origin.strip() != "native":
        return ParsedField(Presence.VALUE), ParsedField(Presence.VALUE), (
            f"unsupported amount origin {origin!r}"
        )
    if not isinstance(value, str):
        return ParsedField(Presence.VALUE), ParsedField(Presence.VALUE), (
            "native amount is not text"
        )
    native = parse_amount_decimal({"amount_decimal": value})
    if native.error:
        return native, ParsedField(Presence.VALUE, value=unit), (
            "native amount is unsafe: " + native.error
        )
    if not isinstance(unit, str) or not _CURRENCY_RE.fullmatch(unit):
        return native, ParsedField(Presence.VALUE, value=unit), (
            "native currency is malformed"
        )
    if not isinstance(evidence, str) or not evidence.strip():
        return native, ParsedField(Presence.VALUE, value=unit), (
            "native evidence is blank"
        )
    return native, ParsedField(Presence.VALUE, value=unit), None


def invariant_violations(row: Mapping[str, Any]) -> list[str]:
    violations: list[str] = []
    amount = row.get("amount_minor")
    currency = row.get("currency_code")
    version = row.get("row_version")
    superseded_amount = row.get("superseded_amount_minor")
    superseded_currency = row.get("superseded_currency")
    numeric_amount = isinstance(amount, int) and not isinstance(amount, bool)
    if not numeric_amount or amount < 0:
        violations.append("ck_amount_contract_nonnegative")
    if not numeric_amount or amount >= MAX_AMOUNT_MINOR:
        violations.append("ck_amount_contract_envelope")
    if currency != "CNY":
        violations.append("ck_amount_contract_currency")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        violations.append("ck_amount_contract_row_version")
    if isinstance(version, int) and version > 1:
        if superseded_amount is None or superseded_currency is None:
            violations.append("ck_amount_contract_superseded_pair")
    if superseded_amount is not None:
        if not isinstance(superseded_amount, int) or superseded_amount < 0:
            violations.append("ck_amount_contract_superseded_nonnegative")
    if superseded_currency is not None and superseded_currency != "CNY":
        violations.append("ck_amount_contract_superseded_currency")
    return violations


def _message_id(source: Mapping[str, Any]) -> str | None:
    value = source.get("message_id")
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def evaluate_source(
    source: Mapping[str, Any],
    *,
    transport_generation: str = "old",
) -> Evaluation:
    amount = parse_amount(source)
    currency = parse_currency(source)
    version = parse_row_version(source)
    native_amount, native_unit, native_error = parse_native_credential(source)

    if amount.error:
        return Evaluation(
            Disposition.REJECTED,
            "amount_field",
            amount.error,
            field_errors=[amount.error],
        )
    if currency.error:
        return Evaluation(
            Disposition.REJECTED,
            "currency_field",
            currency.error,
            field_errors=[currency.error],
        )
    if version.error:
        return Evaluation(
            Disposition.REJECTED,
            "row_version_field",
            version.error,
            field_errors=[version.error],
        )
    if version.presence is Presence.ABSENT:
        if transport_generation == "new":
            return Evaluation(
                Disposition.REJECTED,
                "row_version_missing",
                "new declaration has no row version carrier",
            )
        return Evaluation(
            Disposition.REVIEW,
            "row_version_missing",
            "legacy row has no declaration version",
        )
    if version.presence is Presence.NULL:
        if transport_generation == "new":
            return Evaluation(
                Disposition.REJECTED,
                "row_version_null",
                "new contract forbids a NULL row version",
            )
        return Evaluation(
            Disposition.REVIEW,
            "row_version_null",
            "legacy row explicitly declares a NULL version",
        )
    if version.value == LEGACY_ROW_VERSION:
        generation = "legacy"
    elif version.value == CURRENT_ROW_VERSION:
        generation = "current"
    else:
        return Evaluation(
            Disposition.REVIEW,
            "unknown_declaration_epoch",
            f"declaration version {version.value} is not recognized",
        )

    if amount.presence is Presence.ABSENT:
        if generation == "legacy":
            return Evaluation(
                Disposition.REVIEW, "amount_missing", "legacy row has no amount carrier"
            )
        return Evaluation(
            Disposition.REJECTED, "amount_missing", "new contract requires an amount"
        )
    if amount.presence is Presence.NULL:
        if generation == "legacy":
            return Evaluation(
                Disposition.REVIEW,
                "amount_null",
                "legacy row explicitly declares a NULL amount",
            )
        return Evaluation(
            Disposition.REJECTED,
            "amount_null",
            "new contract forbids a NULL amount",
        )
    if currency.presence is Presence.ABSENT:
        if generation == "legacy":
            return Evaluation(
                Disposition.REVIEW,
                "currency_missing",
                "legacy row has no currency carrier",
            )
        return Evaluation(
            Disposition.REJECTED, "currency_missing", "new contract requires a currency"
        )
    if currency.presence is Presence.NULL:
        if generation == "legacy":
            return Evaluation(
                Disposition.REVIEW,
                "currency_null",
                "legacy row explicitly declares a NULL currency",
            )
        return Evaluation(
            Disposition.REJECTED,
            "currency_null",
            "new contract forbids a NULL currency",
        )

    if native_error:
        return Evaluation(
            Disposition.REJECTED,
            "native_credential",
            native_error,
            field_errors=[native_error],
        )
    if generation == "current" and native_amount.presence is not Presence.VALUE:
        return Evaluation(
            Disposition.REJECTED,
            "native_credential_missing",
            "new contract requires an exact native amount credential",
        )
    if native_amount.presence is Presence.VALUE:
        if native_amount.value != amount.value:
            return Evaluation(
                Disposition.REJECTED,
                "native_credential_conflict",
                f"native amount {native_amount.value} differs from declared "
                f"amount {amount.value}",
            )
        if native_unit.value != currency.value:
            return Evaluation(
                Disposition.REVIEW,
                "native_currency_unverifiable",
                f"native currency {native_unit.value} cannot attest "
                f"{currency.value}",
            )

    message_id = _message_id(source)
    if message_id is None:
        return Evaluation(
            Disposition.REJECTED, "message_id_missing", "row has no message identifier"
        )
    candidate = {
        "message_id": message_id,
        "amount_minor": amount.value,
        "currency_code": currency.value,
        "row_version": LEGACY_ROW_VERSION,
        "source_row_version": version.value,
        "superseded_amount_minor": None,
        "superseded_currency": None,
    }
    violations = invariant_violations(candidate)
    if violations:
        return Evaluation(
            Disposition.REJECTED,
            "whole_row",
            "merged contract row violates " + ", ".join(violations),
            whole_row_violations=violations,
        )
    return Evaluation(
        Disposition.ACCEPTED,
        "ingested",
        f"declaration epoch {version.value} accepted exactly",
        row=candidate,
    )


_CORRECTION_KEYS = {
    "amount_minor": "amount_minor",
    "amount_decimal": "amount_decimal",
    "amount_text": "amount_decimal",
    "currency_code": "currency_code",
    "currency": "currency_code",
    "superseded_amount_minor": "superseded_amount_minor",
    "superseded_currency": "superseded_currency",
    "native_value": "native_value",
    "native_amount": "native_value",
    "native_unit": "native_unit",
    "native_currency": "native_unit",
    "native_evidence": "native_evidence",
    "native_credential": "native_evidence",
    "amount_origin": "amount_origin",
}


def _normalize_patch(payload: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    normalized: dict[str, Any] = {}
    unknown: list[str] = []
    conflicts: set[str] = set()
    for key, value in payload.items():
        target = _CORRECTION_KEYS.get(key)
        if target is None:
            unknown.append(str(key))
            continue
        if target in normalized and normalized[target] != value:
            conflicts.add(target)
        normalized.setdefault(target, value)
    return normalized, unknown


def _row_from_db(current: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "message_id": str(current["message_id"]),
        "amount_minor": int(current["amount_minor"]),
        "currency_code": str(current["currency_code"]),
        "row_version": int(current["row_version"]),
        "source_row_version": int(current["source_row_version"]),
        "superseded_amount_minor": (
            None
            if current.get("superseded_amount_minor") is None
            else int(current["superseded_amount_minor"])
        ),
        "superseded_currency": current.get("superseded_currency"),
    }


def prepare_correction(
    payload: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    expected_row_version: int,
    operator: str,
) -> Evaluation:
    current_version = current.get("row_version")
    if expected_row_version != current_version:
        return Evaluation(
            Disposition.REJECTED,
            "stale_expected_version",
            f"expected row version {expected_row_version} but current row is "
            f"{current_version}",
        )
    normalized, unknown = _normalize_patch(payload)
    if unknown:
        return Evaluation(
            Disposition.REVIEW,
            "unknown_patch_fields",
            "unrecognized fields require manual review: " + ", ".join(sorted(unknown)),
        )
    if not normalized:
        return Evaluation(
            Disposition.REJECTED, "empty_patch", "correction supplies no fields"
        )

    currency_alias_values = [
        value
        for key, value in payload.items()
        if _CORRECTION_KEYS.get(key) == "currency_code"
    ]
    if len(currency_alias_values) > 1 and (
        currency_alias_values[0] != currency_alias_values[1]
    ):
        return Evaluation(
            Disposition.REJECTED,
            "patch_field_conflict",
            "supplied currency aliases disagree",
        )
    amount_alias_values = [
        value
        for key, value in payload.items()
        if _CORRECTION_KEYS.get(key) == "amount_minor"
    ]
    if len(amount_alias_values) > 1 and (
        amount_alias_values[0] != amount_alias_values[1]
    ):
        return Evaluation(
            Disposition.REJECTED,
            "patch_field_conflict",
            "supplied amount carriers disagree",
        )

    amount = parse_amount(normalized)
    currency = parse_currency(normalized)
    native_amount, native_unit, native_error = parse_native_credential(normalized)
    if amount.error:
        return Evaluation(
            Disposition.REJECTED,
            "amount_field",
            amount.error,
            field_errors=[amount.error],
        )
    if currency.error:
        return Evaluation(
            Disposition.REJECTED,
            "currency_field",
            currency.error,
            field_errors=[currency.error],
        )
    if amount.presence is Presence.NULL:
        return Evaluation(
            Disposition.REJECTED, "amount_null", "new contract forbids a NULL amount"
        )
    if currency.presence is Presence.NULL:
        return Evaluation(
            Disposition.REJECTED,
            "currency_null",
            "new contract forbids a NULL currency",
        )
    if native_error:
        return Evaluation(
            Disposition.REJECTED,
            "native_credential",
            native_error,
            field_errors=[native_error],
        )

    candidate = _row_from_db(current)
    changed = False
    explicit_superseded = any(
        key in normalized
        for key in ("superseded_amount_minor", "superseded_currency")
    )
    if amount.presence is Presence.VALUE:
        changed |= candidate["amount_minor"] != amount.value
        candidate["amount_minor"] = amount.value
    if currency.presence is Presence.VALUE:
        changed |= candidate["currency_code"] != currency.value
        candidate["currency_code"] = currency.value

    for key, column in (
        ("superseded_amount_minor", "superseded_amount_minor"),
        ("superseded_currency", "superseded_currency"),
    ):
        if key not in normalized:
            continue
        raw_value = normalized[key]
        if raw_value is None:
            candidate[column] = None
        elif key == "superseded_amount_minor":
            if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                return Evaluation(
                    Disposition.REJECTED,
                    "superseded_field",
                    "superseded amount is not an integer",
                )
            candidate[column] = raw_value
        else:
            if not isinstance(raw_value, str) or not _CURRENCY_RE.fullmatch(raw_value):
                return Evaluation(
                    Disposition.REJECTED,
                    "superseded_field",
                    "superseded currency is malformed",
                )
            candidate[column] = raw_value
        changed = True

    if native_amount.presence is Presence.VALUE:
        if native_amount.value != candidate["amount_minor"]:
            return Evaluation(
                Disposition.REJECTED,
                "native_credential_conflict",
                "supplied native credential does not attest the merged amount",
            )
        if native_unit.value != candidate["currency_code"]:
            return Evaluation(
                Disposition.REVIEW,
                "native_currency_unverifiable",
                "supplied native currency cannot attest the merged currency",
            )

    if not changed:
        return Evaluation(
            Disposition.REJECTED,
            "noop_correction",
            "correction changes no mutable contract field",
        )

    if current_version == LEGACY_ROW_VERSION and not explicit_superseded:
        candidate["superseded_amount_minor"] = current["amount_minor"]
        candidate["superseded_currency"] = current["currency_code"]
    candidate["row_version"] = current_version + 1

    violations = invariant_violations(candidate)
    if violations:
        return Evaluation(
            Disposition.REJECTED,
            "whole_row",
            "merged row violates " + ", ".join(violations),
            whole_row_violations=violations,
        )
    return Evaluation(
        Disposition.ACCEPTED,
        "corrected",
        f"operator {operator} advanced row version "
        f"{current_version} -> {candidate['row_version']}",
        row=candidate,
    )


def parse_payload(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, f"payload is not valid JSON: {exc}"
    if not isinstance(payload, dict):
        return None, "payload must be a JSON object"
    return payload, None


def source_mapping_from_staging(
    row: Mapping[str, Any], *, generation: str
) -> dict[str, Any]:
    """Rebuild a source declaration without losing absence versus NULL."""

    mapping: dict[str, Any] = {"message_id": row["message_id"]}
    amount_carriers = {
        part.strip()
        for part in (row.get("amount_carriers") or "").split(",")
        if part.strip()
    }
    if "minor" in amount_carriers:
        mapping["amount_minor"] = row.get("amount_minor")
    if "decimal" in amount_carriers:
        column = "amount_text" if generation == "old" else "amount_decimal"
        mapping["amount_decimal"] = row.get(column)
    if bool(row.get("currency_present")):
        column = "currency" if generation == "old" else "currency_code"
        mapping["currency_code"] = row.get(column)
    if bool(row.get("row_version_present")):
        mapping["row_version"] = row.get("row_version")
    native_carriers = {
        part.strip()
        for part in (row.get("native_carriers") or "").split(",")
        if part.strip()
    }
    native_columns = {
        "origin": "amount_origin",
        "value": "native_amount" if generation == "old" else "native_value",
        "unit": "native_currency" if generation == "old" else "native_unit",
        "evidence": (
            "native_credential" if generation == "old" else "native_evidence"
        ),
    }
    for token, column in native_columns.items():
        if token not in native_carriers:
            continue
        if token == "origin" and generation == "new":
            mapping["amount_origin"] = "native"
        else:
            mapping[
                "native_value"
                if token == "value"
                else "native_unit"
                if token == "unit"
                else "native_evidence"
                if token == "evidence"
                else "amount_origin"
            ] = row.get(column)
    return mapping


def select_source_rows(
    conn: Any,
    *,
    message_ids: list[str] | None = None,
    limit: int | None = None,
    order_desc: bool = False,
    generation: str = "old",
    table_name: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    import sqlalchemy as sa

    if table_name is None:
        table_name = (
            "source_message_old"
            if generation == "old"
            else "source_message_new"
        )
    statement = f"SELECT * FROM {table_name}"
    params: dict[str, Any] = {}
    if message_ids is not None:
        placeholders = ",".join(
            f":id_{index}" for index in range(len(message_ids))
        )
        statement += f" WHERE message_id IN ({placeholders})"
        params.update(
            {f"id_{index}": value for index, value in enumerate(message_ids)}
        )
    if order_desc:
        statement += " ORDER BY message_id DESC"
    if limit is not None:
        statement += " LIMIT :limit"
        params["limit"] = limit
    rows = [
        dict(row)
        for row in conn.execute(sa.text(statement), params).mappings()
    ]
    return rows, len(rows)


__all__ = [
    "CURRENT_ROW_VERSION",
    "Disposition",
    "Evaluation",
    "LEGACY_ROW_VERSION",
    "MAX_AMOUNT_MINOR",
    "Presence",
    "RunReport",
    "evaluate_source",
    "invariant_violations",
    "parse_amount",
    "parse_amount_decimal",
    "parse_amount_minor",
    "parse_currency",
    "parse_native_credential",
    "parse_payload",
    "parse_row_version",
    "prepare_correction",
    "select_source_rows",
    "source_mapping_from_staging",
]
