"""Global exact nearest-rank quantiles for sealed Joblib measurement shards.

The module solves the shard-aggregation problem described in the GSB
measurement-audit task:

* Quantiles are computed once over the *global* deduplicated measurement set,
  never by averaging or merging per-shard P50/P95 values.  The result is
  therefore invariant to how the same records are partitioned into shards.
* Repeated submissions of the same ``measurement_id`` collapse to one rank;
  genuinely duplicated values belonging to distinct measurements keep every
  rank.  Zeros are handled with exact decimal ordering so a duplicate-zero
  block sitting on a rank boundary cannot move the answer.
* Every raw occurrence (shard, position, source version, value, voucher) is
  retained in a durable SQLite ledger.  Published report versions are
  write-once snapshots with a SHA-256 digest and a full ranked roster, so an
  already issued result can be re-audited against its original ranks even
  after official corrections arrive.  Corrections produce a *new* report
  version; old versions stay frozen.
* Shard files are hashed by bytes and ingested once; re-sending the same
  original partial shards is a no-op.  The source stream is consumed in a
  single pass and all sorting/ranking happens in SQLite with bounded page
  cache, keeping resident memory far below the 160 MiB budget.

Typical library use::

    from joblib.quantile_audit import AuditLedger

    with AuditLedger("./audit-state") as ledger:
        ledger.ingest_directory("./sealed-shards")
        ledger.ingest_corrections("./correction-vouchers")
        report_v1 = ledger.publish("v1", corrections=None)
        report_v2 = ledger.publish("v2", corrections="all")
        ledger.verify_report("v1")
        ledger.export_details("v2", "./audit-export")

Command line::

    python -m joblib.quantile_audit run \\
        --state ./audit-state --shards ./sealed-shards \\
        --corrections ./correction-vouchers --export ./audit-export

The accepted shard shapes are documented in ``QUANTILE_AUDIT.md`` at the
repository root.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import struct
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

__all__ = [
    "REPORT_SCHEMA",
    "MEMORY_BUDGET_MIB",
    "QuantileAuditError",
    "ShardFormatError",
    "MissingMeasurementId",
    "CorrectionTargetNotFound",
    "ReportAlreadyIssued",
    "ReportVerificationError",
    "canonical_decimal",
    "canonical_value_key",
    "decimal_sort_key",
    "nearest_rank",
    "quantile_ranks",
    "nearest_rank_summary",
    "json_safe",
    "AuditLedger",
    "IngestResult",
    "write_demo_dataset",
    "run_pipeline",
    "run_quantile_audit",
    "peak_rss_mib",
    "main",
]

REPORT_SCHEMA = "gsb.joblib.shard-quantile-report/1"
LEDGER_SCHEMA_VERSION = 1
MEMORY_BUDGET_MIB = 160
TIE_INLINE_LIMIT = 20_000

ID_KEYS = (
    "measurement_id",
    "measure_id",
    "measurementid",
    "measurement_no",
    "measurement_number",
    "sample_id",
    "record_id",
    "meas_id",
    "measurement_key",
    "mid",
    "uid",
    "id",
)

VALUE_KEYS = (
    "measurement_value",
    "measured_value",
    "value",
    "val",
    "reading",
    "result",
    "amount",
    "measure",
    "measurement",
    "score",
    "v",
)

SOURCE_VERSION_KEYS = ("source_version", "sourceversion", "source", "source_revision")
CORRECTION_KEYS = (
    "corrections",
    "correction",
    "vouchers",
    "voucher",
    "correction_voucher",
)
ENVELOPE_RECORD_KEYS = (
    "records",
    "measurements",
    "rows",
    "samples",
    "items",
    "observations",
    "record_list",
    "data",
)
SHARD_SUFFIXES = {".joblib", ".pkl", ".pickle", ".json", ".jsonl", ".ndjson", ".csv"}


class QuantileAuditError(Exception):
    """Base class for all quantile-audit failures."""


class ShardFormatError(QuantileAuditError):
    """A shard cannot be interpreted as sealed measurement records."""


class MissingMeasurementId(ShardFormatError):
    """A record has no usable measurement identity."""


class CorrectionTargetNotFound(QuantileAuditError):
    """A correction voucher references a measurement absent from the scope."""


class ReportAlreadyIssued(QuantileAuditError):
    """A report version already exists with a different specification."""


class ReportVerificationError(QuantileAuditError):
    """A persisted report fails digest or rank recomputation checks."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_canonical(obj: Any) -> str:
    payload = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=json_safe,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def json_safe(value: Any) -> Any:
    """Convert numpy scalars, Decimals and other common values to JSON data."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ShardFormatError(f"non-finite numeric value: {value!r}")
        if value == 0:
            return 0
        integral = value == value.to_integral_value()
        return int(value) if integral else float(value)
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return json_safe(item())
        except Exception:
            pass
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_safe(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return str(value)


def canonical_decimal(value: Any) -> Decimal:
    """Return the normalized exact Decimal for a numeric measurement value."""
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, float):
        if not math_isfinite(value):
            raise ShardFormatError(f"non-finite numeric value: {value!r}")
        decimal_value = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            raise ShardFormatError("empty numeric value")
        try:
            decimal_value = Decimal(text)
        except InvalidOperation as exc:
            raise ShardFormatError(f"cannot parse numeric value {value!r}") from exc
    else:
        item = getattr(value, "item", None)
        if callable(item):
            return canonical_decimal(item())
        raise ShardFormatError(f"unsupported numeric value type {type(value).__name__}")
    if not decimal_value.is_finite():
        raise ShardFormatError(f"non-finite numeric value: {value!r}")
    normalized = decimal_value.normalize()
    if normalized == 0:
        return Decimal(0)
    return normalized


def math_isfinite(value: float) -> bool:
    import math

    return math.isfinite(value)


def canonical_value_key(value: Any) -> str:
    """Canonical equality key: normalized plain decimal string."""
    decimal_value = canonical_decimal(value)
    if decimal_value == 0:
        return "0"
    return format(decimal_value, "f")


def decimal_sort_key(value: Any) -> bytes:
    """Lexicographically sortable binary key with exact Decimal ordering.

    Equal numeric values (``0`` and ``-0.0``, ``1`` and ``1.0``) share a key.
    The encoding is sign-prefixed plus a biased fixed-width most-significant
    exponent and the significant digit stream terminated by ``NUL``, which
    behaves like infinite trailing zero padding.
    """
    decimal_value = canonical_decimal(value)
    if decimal_value == 0:
        return b"\x02"
    sign, digits, exponent = decimal_value.as_tuple()
    digit_text = "".join(str(digit) for digit in digits).lstrip("0") or "0"
    top_exponent = exponent + len(digits) - 1
    biased = top_exponent + (1 << 31)
    if not 0 <= biased <= 0xFFFFFFFF:
        raise ShardFormatError(
            f"decimal exponent out of sortable range: {top_exponent}"
        )
    magnitude = struct.pack(">I", biased) + digit_text.encode("ascii") + b"\x00"
    if sign:
        complemented = bytes(byte ^ 0xFF for byte in magnitude)
        return b"\x01" + complemented
    return b"\x03" + magnitude


def nearest_rank(n: int, probability_num: int, probability_den: int) -> int:
    """1-based nearest-rank index ``ceil(p * n)`` using integer arithmetic."""
    if n <= 0:
        raise QuantileAuditError("nearest rank requires at least one measurement")
    if not 0 < probability_num <= probability_den:
        raise QuantileAuditError("probability must lie in (0, 1]")
    return (probability_num * n + probability_den - 1) // probability_den


def quantile_ranks(n: int) -> dict[str, int]:
    """Return the 1-based nearest-rank positions for P50 and P95."""
    return {
        "p50": nearest_rank(n, 1, 2),
        "p95": nearest_rank(n, 19, 20),
    }


def nearest_rank_summary(values: Sequence[Any] | Iterable[Any]) -> dict[str, Any]:
    """Reference helper: exact nearest-rank P50/P95 over plain scalar values.

    This performs no identity deduplication; callers pass the effective
    measurement values.  It is also useful as an independent oracle in tests.
    """
    ordered = sorted(values, key=decimal_sort_key)
    n = len(ordered)
    ranks = quantile_ranks(n)
    result: dict[str, Any] = {"n_total": n, "quantiles": {}}
    for name, rank in ranks.items():
        probability = 0.5 if name == "p50" else 0.95
        selected = ordered[rank - 1]
        qkey = canonical_value_key(selected)
        qsk = decimal_sort_key(selected)
        below = sum(1 for item in ordered if decimal_sort_key(item) < qsk)
        equal = sum(1 for item in ordered if canonical_value_key(item) == qkey)
        result["quantiles"][name] = {
            "probability": probability,
            "rank": rank,
            "value": json_safe(selected),
            "value_key": qkey,
            "count_below": below,
            "count_equal": equal,
            "count_above": n - below - equal,
        }
    return result


# === PART 2: record extraction and shard adapters ===


@dataclass(frozen=True)
class CorrectionVoucher:
    correction_id: str
    measurement_id: str
    new_value_key: str
    new_sort_key: bytes
    new_value_json: str
    old_value_key: str | None
    source_version: str | None
    authority: str | None
    issued_at: str | None
    voucher_json: str
    voucher_sha256: str


@dataclass
class ExtractedRecord:
    measurement_id: str
    value_raw: Any
    value_key: str
    sort_key: bytes
    value_json: str
    value_kind: str
    source_version: str | None
    extra_json: str | None
    corrections: list[CorrectionVoucher] = field(default_factory=list)


@dataclass
class ShardView:
    metadata: dict[str, Any]
    records: Iterable[Any]
    corrections: list[CorrectionVoucher]


@dataclass
class IngestResult:
    shard_key: str
    shard_id: str
    source_version: str
    path: str | None
    record_count: int
    inserted: bool
    skipped_duplicate_shard: bool
    corrections_ingested: int
    seal_check: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "shard_key": self.shard_key,
            "shard_id": self.shard_id,
            "source_version": self.source_version,
            "path": self.path,
            "record_count": self.record_count,
            "inserted": self.inserted,
            "skipped_duplicate_shard": self.skipped_duplicate_shard,
            "corrections_ingested": self.corrections_ingested,
            "seal_check": self.seal_check,
            "error": self.error,
        }


def _norm_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_").replace(" ", "_")


def _pick_field(
    fields: dict[str, Any], candidates: Sequence[str]
) -> tuple[str, Any] | None:
    normalized = {_norm_key(key): (key, value) for key, value in fields.items()}
    for candidate in candidates:
        target = _norm_key(candidate)
        if target in normalized:
            return normalized[target]
    return None


def _is_numberish(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float, Decimal)):
        return True
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return isinstance(item(), (int, float, Decimal, bool))
        except Exception:
            return False
    if isinstance(value, str):
        try:
            Decimal(value.strip().replace(",", ""))
            return True
        except Exception:
            return False
    return False


def _coerce_id(value: Any) -> str:
    item = getattr(value, "item", None)
    if callable(item):
        try:
            value = item()
        except Exception:
            pass
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    if not text:
        raise MissingMeasurementId("measurement id is empty")
    return text


def normalize_correction(voucher: Any, fallback_index: int = 0) -> CorrectionVoucher:
    if isinstance(voucher, CorrectionVoucher):
        return voucher
    body: dict[str, Any]
    if isinstance(voucher, dict):
        body = dict(voucher)
    elif isinstance(voucher, (tuple, list)) and len(voucher) >= 3:
        body = {
            "correction_id": f"CORR-{fallback_index:04d}",
            "measurement_id": voucher[0],
            "new_value": voucher[1],
            "old_value": voucher[2] if len(voucher) > 2 else None,
        }
    else:
        raise ShardFormatError(
            f"unsupported correction voucher: {type(voucher).__name__}"
        )

    id_field = _pick_field(
        body, ("correction_id", "correctionid", "voucher_id", "id", "correction_no")
    )
    mid_field = _pick_field(
        body,
        (
            "measurement_id",
            "measure_id",
            "measurementid",
            "target_id",
            "measurement_key",
        ),
    )
    new_field = _pick_field(
        body, ("new_value", "corrected_value", "correction_value", "newvalue", "value")
    )
    if mid_field is None or new_field is None:
        raise ShardFormatError(
            "correction voucher requires measurement id and new value"
        )
    measurement_id = _coerce_id(mid_field[1])
    new_key = canonical_value_key(new_field[1])
    new_decimal = canonical_decimal(new_field[1])
    new_value_json = json.dumps(json_safe(new_field[1]), ensure_ascii=False)

    old_field = _pick_field(
        body, ("old_value", "original_value", "expected_value", "previous_value")
    )
    old_key = (
        canonical_value_key(old_field[1])
        if old_field is not None and old_field[1] is not None
        else None
    )

    sv_field = _pick_field(body, SOURCE_VERSION_KEYS)
    source_version = (
        str(sv_field[1]).strip()
        if sv_field is not None and sv_field[1] is not None
        else None
    )
    authority_field = _pick_field(
        body, ("authority", "issuer", "issued_by", "source", "issuing_authority")
    )
    authority = (
        str(authority_field[1])
        if authority_field is not None and authority_field[1] is not None
        else None
    )
    issued_field = _pick_field(
        body, ("issued_at", "issuedat", "timestamp", "issued_time", "date")
    )
    issued_at = (
        str(issued_field[1])
        if issued_field is not None and issued_field[1] is not None
        else None
    )

    voucher_json = json.dumps(
        body, ensure_ascii=False, sort_keys=True, default=json_safe
    )
    voucher_sha = sha256_bytes(voucher_json.encode("utf-8"))
    correction_id = (
        _coerce_id(id_field[1]) if id_field is not None else f"CORR-{voucher_sha[:16]}"
    )
    return CorrectionVoucher(
        correction_id=correction_id,
        measurement_id=measurement_id,
        new_value_key=new_key,
        new_sort_key=decimal_sort_key(new_decimal),
        new_value_json=new_value_json,
        old_value_key=old_key,
        source_version=source_version,
        authority=authority,
        issued_at=issued_at,
        voucher_json=voucher_json,
        voucher_sha256=voucher_sha,
    )


def _extract_embedded_corrections(fields: dict[str, Any]) -> list[CorrectionVoucher]:
    corrections: list[CorrectionVoucher] = []
    for key, value in fields.items():
        if _norm_key(key) not in {_norm_key(k) for k in CORRECTION_KEYS}:
            continue
        if isinstance(value, dict):
            corrections.append(normalize_correction(value, len(corrections)))
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    corrections.append(normalize_correction(item, index))
    return corrections


def _field_mapping(item: Any) -> dict[str, Any] | None:
    if isinstance(item, dict):
        return item
    fields = getattr(item, "_fields", None)
    if fields is not None:
        return dict(zip(fields, (getattr(item, name) for name in fields)))
    dtype = getattr(item, "dtype", None)
    names = getattr(dtype, "names", None) if dtype is not None else None
    if names is not None and hasattr(item, "__getitem__"):
        try:
            return {name: item[name] for name in names}
        except Exception:
            return None
    if hasattr(item, "__dict__") and getattr(item, "__dict__"):
        return dict(vars(item))
    if hasattr(item, "__slots__"):
        slots = getattr(item, "__slots__")
        if isinstance(slots, str):
            slots = (slots,)
        mapped = {}
        for name in slots:
            try:
                mapped[name] = getattr(item, name)
            except AttributeError:
                continue
        if mapped:
            return mapped
    return None


def normalize_record(
    item: Any, seq: int, default_source_version: str | None
) -> ExtractedRecord:
    corrections: list[CorrectionVoucher] = []

    if isinstance(item, (tuple, list)) and not isinstance(item, (str, bytes)):
        pair = _id_value_pair(item)
        if pair is not None:
            measurement_id, raw_value, extra = pair
        else:
            mapping = _field_mapping(item)
            if mapping is None:
                raise ShardFormatError(
                    f"record {seq}: unsupported sequence record {type(item).__name__}"
                )
            return _normalize_mapping_record(mapping, seq, default_source_version)
    else:
        mapping = _field_mapping(item)
        if mapping is not None:
            return _normalize_mapping_record(mapping, seq, default_source_version)
        if _is_numberish(item):
            raise MissingMeasurementId(
                f"record {seq}: bare numeric value without measurement id: {item!r}"
            )
        raise ShardFormatError(
            f"record {seq}: unsupported record type {type(item).__name__}"
        )

    value_key = canonical_value_key(raw_value)
    decimal_value = canonical_decimal(raw_value)
    value_json = json.dumps(json_safe(raw_value), ensure_ascii=False)
    extra_json = json.dumps(json_safe(extra), ensure_ascii=False) if extra else None
    return ExtractedRecord(
        measurement_id=measurement_id,
        value_raw=raw_value,
        value_key=value_key,
        sort_key=decimal_sort_key(decimal_value),
        value_json=value_json,
        value_kind=type(raw_value).__name__,
        source_version=default_source_version,
        extra_json=extra_json,
        corrections=corrections,
    )


def _id_value_pair(item: Sequence[Any]) -> tuple[str, Any, list[Any]] | None:
    if len(item) < 2:
        return None
    first, second = item[0], item[1]
    if (
        not isinstance(first, (tuple, list))
        and _is_id_like(first)
        and _is_numberish(second)
    ):
        return _coerce_id(first), second, list(item[2:])
    if _is_numberish(first) and _is_id_like(second):
        return _coerce_id(second), first, list(item[2:])
    return None


def _is_id_like(value: Any) -> bool:
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return True
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _is_id_like(item())
        except Exception:
            return False
    return False


def _normalize_mapping_record(
    fields: dict[str, Any], seq: int, default_source_version: str | None
) -> ExtractedRecord:
    id_field = _pick_field(fields, ID_KEYS)
    value_field = _pick_field(fields, VALUE_KEYS)
    if id_field is None:
        raise MissingMeasurementId(
            f"record {seq}: no measurement id field; "
            f"keys={sorted(str(k) for k in fields)[:12]}"
        )
    if value_field is None:
        nested = None
        for key, value in fields.items():
            if isinstance(value, dict):
                nested = _pick_field(value, VALUE_KEYS)
                if nested is not None:
                    value_field = (key, nested[1])
                    break
        if value_field is None:
            raise ShardFormatError(
                f"record {seq}: no value field; "
                f"keys={sorted(str(k) for k in fields)[:12]}"
            )

    measurement_id = _coerce_id(id_field[1])
    raw_value = value_field[1]
    if isinstance(raw_value, dict):
        nested = _pick_field(raw_value, VALUE_KEYS)
        if nested is None:
            raise ShardFormatError(
                f"record {seq}: nested value mapping has no numeric value"
            )
        raw_value = nested[1]

    value_key = canonical_value_key(raw_value)
    decimal_value = canonical_decimal(raw_value)
    value_json = json.dumps(json_safe(raw_value), ensure_ascii=False)

    source_version = default_source_version
    source_field = _pick_field(fields, SOURCE_VERSION_KEYS)
    if source_field is not None and source_field[1] is not None:
        source_version = str(source_field[1]).strip()

    corrections = _extract_embedded_corrections(fields)

    chosen = {_norm_key(id_field[0]), _norm_key(value_field[0])}
    for correction_key in CORRECTION_KEYS:
        chosen.add(_norm_key(correction_key))
    extras = {
        str(key): json_safe(value)
        for key, value in fields.items()
        if _norm_key(key) not in chosen and not callable(value)
    }
    extra_json = (
        json.dumps(extras, ensure_ascii=False, sort_keys=True) if extras else None
    )

    return ExtractedRecord(
        measurement_id=measurement_id,
        value_raw=raw_value,
        value_key=value_key,
        sort_key=decimal_sort_key(decimal_value),
        value_json=value_json,
        value_kind=type(raw_value).__name__,
        source_version=source_version,
        extra_json=extra_json,
        corrections=corrections,
    )


def _is_record_container(value: Any) -> bool:
    if isinstance(value, (list, tuple)):
        return True
    if isinstance(value, (str, bytes, Mapping)):
        return False
    if hasattr(value, "__iter__"):
        return True
    return hasattr(value, "shape") or hasattr(value, "to_dict")


def shard_view(obj: Any) -> ShardView:
    """Normalize any supported shard object into metadata plus a record stream."""
    if isinstance(obj, ShardView):
        return obj

    if isinstance(obj, dict):
        envelope_key = None
        for key in ENVELOPE_RECORD_KEYS:
            if key in obj and _is_record_container(obj[key]):
                envelope_key = key
                break
        if envelope_key is not None:
            records = obj[envelope_key]
            metadata = {k: v for k, v in obj.items() if k != envelope_key}
            corrections = _extract_embedded_corrections(
                metadata
            ) + _extract_embedded_corrections(obj)
            return ShardView(
                metadata=metadata, records=records, corrections=corrections
            )
        if (
            _pick_field(obj, ID_KEYS) is not None
            and _pick_field(obj, VALUE_KEYS) is not None
        ):
            id_field = _pick_field(obj, ID_KEYS)
            value_field = _pick_field(obj, VALUE_KEYS)
            if _is_columnar_vector(id_field[1]) and _is_columnar_vector(value_field[1]):
                return ShardView(
                    metadata={
                        k: v
                        for k, v in obj.items()
                        if k not in {id_field[0], value_field[0]}
                    },
                    records=_columnar_records(obj, id_field[0], value_field[0]),
                    corrections=_extract_embedded_corrections(obj),
                )
            return ShardView(
                metadata={},
                records=[obj],
                corrections=_extract_embedded_corrections(obj),
            )
        return ShardView(
            metadata={"_map_form": True}, records=_map_form_records(obj), corrections=[]
        )

    mapping = _field_mapping(obj)
    if mapping is not None and _pick_field(mapping, ENVELOPE_RECORD_KEYS) is not None:
        for key in ENVELOPE_RECORD_KEYS:
            field = _pick_field(mapping, (key,))
            if field is not None and _is_record_container(field[1]):
                records = field[1]
                metadata = {
                    k: v for k, v in mapping.items() if _norm_key(k) != _norm_key(key)
                }
                return ShardView(
                    metadata=metadata,
                    records=records,
                    corrections=_extract_embedded_corrections(metadata),
                )

    if isinstance(obj, (list, tuple)):
        if _id_value_pair(obj) is not None:
            return ShardView(metadata={}, records=[obj], corrections=[])
        return ShardView(metadata={}, records=obj, corrections=[])

    if hasattr(obj, "to_dict") and type(obj).__name__ == "DataFrame":
        return ShardView(metadata={}, records=obj.to_dict("records"), corrections=[])

    if hasattr(obj, "__iter__") and not isinstance(obj, (str, bytes)):
        return ShardView(metadata={}, records=iter(obj), corrections=[])

    raise ShardFormatError(
        f"cannot interpret shard object of type {type(obj).__name__}"
    )


def _map_form_records(mapping: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for measurement_id, payload in mapping.items():
        if isinstance(payload, dict):
            record = dict(payload)
            record.setdefault("measurement_id", measurement_id)
            yield record
        else:
            yield {"measurement_id": measurement_id, "value": payload}


def _is_columnar_vector(value: Any) -> bool:
    if isinstance(value, (list, tuple)) and value and not isinstance(value[0], dict):
        return True
    shape = getattr(value, "shape", None)
    if shape is not None and len(shape) == 1:
        return True
    return False


def _columnar_records(
    mapping: dict[str, Any], id_key: str, value_key: str
) -> Iterator[dict[str, Any]]:
    ids = mapping[id_key]
    values = mapping[value_key]
    try:
        length = len(ids)
    except TypeError:
        length = len(values)
    for index in range(length):
        record = {"measurement_id": ids[index], "value": values[index]}
        for key, column in mapping.items():
            if key in {id_key, value_key}:
                continue
            if _is_columnar_vector(column) and len(column) == length:
                record[str(key)] = column[index]
        yield record


def load_joblib_object(path: Path) -> Any:
    try:
        import joblib
    except ImportError as exc:  # pragma: no cover
        raise ShardFormatError("joblib is required to read Joblib shards") from exc
    try:
        return joblib.load(str(path))
    except Exception as exc:
        raise ShardFormatError(f"joblib.load failed for {path}: {exc}") from exc


def iter_jsonl_file(path: Path) -> Iterator[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ShardFormatError(
                    f"{path}:{line_number}: invalid JSON line: {exc}"
                ) from exc
            if isinstance(parsed, dict):
                yield parsed
            else:
                raise ShardFormatError(
                    f"{path}:{line_number}: JSONL record is not an object"
                )


def iter_csv_file(path: Path) -> Iterator[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            yield {key: value for key, value in row.items() if key is not None}


# === PART 3: AuditLedger storage and ingestion ===


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shards (
    shard_key TEXT PRIMARY KEY,
    shard_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    origin TEXT,
    format TEXT,
    byte_size INTEGER,
    sha256 TEXT NOT NULL,
    records_digest TEXT,
    record_count INTEGER NOT NULL DEFAULT 0,
    seal_info TEXT,
    seal_check TEXT NOT NULL DEFAULT 'absent',
    received_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS raw_records (
    occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shard_key TEXT NOT NULL REFERENCES shards(shard_key),
    seq INTEGER NOT NULL,
    shard_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    measurement_id TEXT NOT NULL,
    value_key TEXT NOT NULL,
    sort_key BLOB NOT NULL,
    value_json TEXT NOT NULL,
    value_kind TEXT NOT NULL,
    extra_json TEXT,
    ingested_at TEXT NOT NULL,
    UNIQUE(shard_key, seq)
);
CREATE INDEX IF NOT EXISTS idx_raw_mid ON raw_records(source_version, measurement_id);
CREATE INDEX IF NOT EXISTS idx_raw_sv ON raw_records(source_version);
CREATE TABLE IF NOT EXISTS corrections (
    correction_id TEXT PRIMARY KEY,
    source_version TEXT,
    measurement_id TEXT NOT NULL,
    old_value_key TEXT,
    new_value_key TEXT NOT NULL,
    new_sort_key BLOB NOT NULL,
    new_value_json TEXT,
    authority TEXT,
    issued_at TEXT,
    voucher_json TEXT NOT NULL,
    voucher_sha256 TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corr_mid ON corrections(measurement_id);
CREATE TABLE IF NOT EXISTS measurements (
    source_version TEXT NOT NULL,
    measurement_id TEXT NOT NULL,
    value_key TEXT NOT NULL,
    sort_key BLOB NOT NULL,
    value_json TEXT NOT NULL,
    occurrence_count INTEGER NOT NULL,
    first_shard_key TEXT,
    first_seq INTEGER,
    conflict INTEGER NOT NULL DEFAULT 0,
    conflict_detail TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source_version, measurement_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS reports (
    report_version TEXT PRIMARY KEY,
    source_version TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    correction_digest TEXT NOT NULL,
    parent_version TEXT,
    created_at TEXT NOT NULL,
    n_raw INTEGER NOT NULL,
    n_effective INTEGER NOT NULL,
    n_collapsed INTEGER NOT NULL,
    n_conflicts INTEGER NOT NULL,
    p50_rank INTEGER,
    p50_value_key TEXT,
    p50_value_json TEXT,
    p50_sort_key BLOB,
    p50_below INTEGER,
    p50_equal INTEGER,
    p50_above INTEGER,
    p95_rank INTEGER,
    p95_value_key TEXT,
    p95_value_json TEXT,
    p95_sort_key BLOB,
    p95_below INTEGER,
    p95_equal INTEGER,
    p95_above INTEGER,
    payload_json TEXT NOT NULL,
    report_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'issued'
);
CREATE TABLE IF NOT EXISTS report_rows (
    report_version TEXT NOT NULL,
    rank INTEGER NOT NULL,
    source_version TEXT NOT NULL,
    measurement_id TEXT NOT NULL,
    value_key TEXT NOT NULL,
    sort_key BLOB NOT NULL,
    value_json TEXT NOT NULL,
    base_value_key TEXT NOT NULL,
    correction_id TEXT,
    occurrence_count INTEGER NOT NULL,
    provenance_json TEXT,
    PRIMARY KEY (report_version, rank)
) WITHOUT ROWID;
"""


class AuditLedger:
    """Durable SQLite ledger for shard ingestion, versions and audit reports."""

    def __init__(
        self,
        state_dir: str | Path | None = None,
        *,
        sqlite_path: str | Path | None = None,
    ):
        if sqlite_path is not None:
            self.db_path = Path(sqlite_path)
            self.state_dir = self.db_path.parent
        else:
            self.state_dir = (
                Path(state_dir)
                if state_dir is not None
                else Path.cwd() / "quantile_audit_state"
            )
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = self.state_dir / "quantile_audit.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA temp_store=FILE")
        self.conn.execute("PRAGMA cache_size=-2048")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(_SCHEMA_SQL)
        existing = self.conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if existing is None:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                (str(LEDGER_SCHEMA_VERSION),),
            )
            self.conn.commit()
        elif int(existing["value"]) != LEDGER_SCHEMA_VERSION:
            raise QuantileAuditError(
                f"ledger schema version mismatch: "
                f"{existing['value']} != {LEDGER_SCHEMA_VERSION}"
            )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "AuditLedger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------ ingest

    def ingest_file(
        self,
        path: str | Path,
        *,
        shard_id: str | None = None,
        source_version: str | None = None,
    ) -> IngestResult:
        file_path = Path(path)
        if not file_path.is_file():
            raise ShardFormatError(f"shard file not found: {file_path}")
        digest = hashlib.sha256()
        byte_size = 0
        with file_path.open("rb") as handle:
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                byte_size += len(chunk)
                digest.update(chunk)
        file_sha = digest.hexdigest()
        shard_key = f"sha256:{file_sha}"
        existing = self.conn.execute(
            "SELECT shard_id, source_version, record_count, seal_check "
            "FROM shards WHERE shard_key=?",
            (shard_key,),
        ).fetchone()
        if existing is not None:
            return IngestResult(
                shard_key=shard_key,
                shard_id=existing["shard_id"],
                source_version=existing["source_version"],
                path=str(file_path),
                record_count=existing["record_count"],
                inserted=False,
                skipped_duplicate_shard=True,
                corrections_ingested=0,
                seal_check=existing["seal_check"],
            )

        suffix = file_path.suffix.lower()
        if suffix in {".jsonl", ".ndjson"}:
            view = ShardView(
                metadata={}, records=iter_jsonl_file(file_path), corrections=[]
            )
            fmt = "jsonl"
        elif suffix == ".csv":
            view = ShardView(
                metadata={}, records=iter_csv_file(file_path), corrections=[]
            )
            fmt = "csv"
        elif suffix == ".json":
            with file_path.open("r", encoding="utf-8") as handle:
                obj = json.load(handle)
            view = shard_view(obj)
            fmt = "json"
        else:
            obj = load_joblib_object(file_path)
            view = shard_view(obj)
            fmt = "joblib"
        fallback_id = shard_id or file_path.stem
        return self._ingest_view(
            view,
            shard_key=shard_key,
            shard_id=shard_id,
            source_version=source_version,
            origin=str(file_path),
            fmt=fmt,
            byte_size=byte_size,
            file_sha=file_sha,
            fallback_id=fallback_id,
        )

    def ingest_object(
        self,
        obj: Any,
        *,
        shard_id: str | None = None,
        source_version: str | None = None,
        origin: str | None = None,
        fmt: str = "object",
        shard_key: str | None = None,
        content_sha256: str | None = None,
        byte_size: int | None = None,
    ) -> IngestResult:
        view = shard_view(obj)
        if shard_key is None:
            records = list(view.records)
            normalized: list[ExtractedRecord] = []
            digest = hashlib.sha256()
            for seq, item in enumerate(records):
                record = normalize_record(item, seq, source_version)
                normalized.append(record)
                digest.update(
                    f"{seq}\t{record.measurement_id}\t{record.value_key}\n".encode()
                )
            records_digest = digest.hexdigest()
            key = shard_key or f"records:{records_digest}"
            existing = self.conn.execute(
                "SELECT shard_id, source_version, record_count, seal_check "
                "FROM shards WHERE shard_key=?",
                (key,),
            ).fetchone()
            if existing is not None:
                return IngestResult(
                    shard_key=key,
                    shard_id=existing["shard_id"],
                    source_version=existing["source_version"],
                    path=origin,
                    record_count=existing["record_count"],
                    inserted=False,
                    skipped_duplicate_shard=True,
                    corrections_ingested=0,
                    seal_check=existing["seal_check"],
                )
            resolved_id = shard_id or f"object-{records_digest[:12]}"
            resolved_version = source_version or "v1"
            return self._ingest_normalized(
                normalized,
                view,
                shard_key=key,
                shard_id=resolved_id,
                source_version=resolved_version,
                origin=origin,
                fmt=fmt,
                byte_size=byte_size,
                file_sha=content_sha256 or records_digest,
                records_digest=records_digest,
            )
        return self._ingest_view(
            view,
            shard_key=shard_key,
            shard_id=shard_id or shard_key[:24],
            source_version=source_version,
            origin=origin,
            fmt=fmt,
            byte_size=byte_size,
            file_sha=content_sha256 or shard_key,
            fallback_id=shard_id or shard_key[:24],
        )

    def ingest_directory(
        self,
        directory: str | Path,
        *,
        source_version: str | None = None,
        recursive: bool = True,
    ) -> list[IngestResult]:
        directory_path = Path(directory)
        if not directory_path.is_dir():
            raise ShardFormatError(f"shard directory not found: {directory_path}")
        paths = sorted(
            path
            for path in (
                directory_path.rglob("*") if recursive else directory_path.iterdir()
            )
            if path.is_file()
            and not path.name.startswith(".")
            and path.suffix.lower() in SHARD_SUFFIXES
        )
        results: list[IngestResult] = []
        for path in paths:
            try:
                results.append(self.ingest_file(path, source_version=source_version))
            except ShardFormatError as exc:
                results.append(
                    IngestResult(
                        shard_key=f"error:{path}",
                        shard_id=path.stem,
                        source_version=source_version or "v1",
                        path=str(path),
                        record_count=0,
                        inserted=False,
                        skipped_duplicate_shard=False,
                        corrections_ingested=0,
                        seal_check="error",
                        error=str(exc),
                    )
                )
        return results

    def ingest_corrections(self, source: str | Path | Any) -> int:
        if isinstance(source, (str, Path)):
            path = Path(source)
            if path.is_dir():
                total = 0
                for voucher_path in sorted(path.rglob("*")):
                    if voucher_path.is_file() and voucher_path.suffix.lower() in {
                        ".json",
                        ".jsonl",
                        ".joblib",
                        ".pkl",
                        ".pickle",
                    }:
                        total += self.ingest_corrections(voucher_path)
                return total
            if path.suffix.lower() == ".jsonl":
                vouchers = list(iter_jsonl_file(path))
            elif path.suffix.lower() in {".joblib", ".pkl", ".pickle"}:
                vouchers = load_joblib_object(path)
                if isinstance(vouchers, dict) and "corrections" in vouchers:
                    vouchers = vouchers["corrections"]
            else:
                with path.open("r", encoding="utf-8") as handle:
                    parsed = json.load(handle)
                vouchers = (
                    parsed.get("corrections", parsed)
                    if isinstance(parsed, dict)
                    else parsed
                )
            return self.ingest_corrections_object(vouchers)
        return self.ingest_corrections_object(source)

    def ingest_corrections_object(self, vouchers: Any) -> int:
        if isinstance(vouchers, CorrectionVoucher):
            vouchers = [vouchers]
        elif isinstance(vouchers, dict):
            bundle = vouchers.get("corrections") or vouchers.get("vouchers")
            if isinstance(bundle, (list, tuple)):
                vouchers = bundle
            else:
                vouchers = [vouchers]
        elif not isinstance(vouchers, (list, tuple)):
            vouchers = list(vouchers)
        count = 0
        now = utc_now_iso()
        try:
            for index, voucher in enumerate(vouchers):
                correction = normalize_correction(voucher, index)
                cursor = self.conn.execute(
                    """
                    INSERT INTO corrections (
                        correction_id, source_version, measurement_id, old_value_key,
                        new_value_key, new_sort_key, new_value_json,
                        authority, issued_at,
                        voucher_json, voucher_sha256, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(correction_id) DO NOTHING
                    """,
                    (
                        correction.correction_id,
                        correction.source_version,
                        correction.measurement_id,
                        correction.old_value_key,
                        correction.new_value_key,
                        correction.new_sort_key,
                        correction.new_value_json,
                        correction.authority,
                        correction.issued_at,
                        correction.voucher_json,
                        correction.voucher_sha256,
                        now,
                    ),
                )
                count += cursor.rowcount
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return count

    # ------------------------------------------------------------- internals

    def _resolve_shard_identity(
        self,
        view: ShardView,
        *,
        shard_id: str | None,
        source_version: str | None,
        fallback_id: str,
    ) -> tuple[str, str, dict[str, Any], str]:
        metadata = view.metadata if isinstance(view.metadata, dict) else {}
        meta_id = _pick_field(
            metadata, ("shard_id", "shard", "shard_no", "shard_name", "id")
        )
        resolved_id = shard_id or (
            str(meta_id[1])
            if meta_id is not None and meta_id[1] is not None
            else fallback_id
        )
        meta_version = _pick_field(metadata, SOURCE_VERSION_KEYS)
        resolved_version = source_version or (
            str(meta_version[1]).strip()
            if meta_version is not None and meta_version[1] is not None
            else "v1"
        )
        seal = (
            metadata.get("seal")
            or metadata.get("sealed")
            or metadata.get("seal_info")
            or metadata.get("proof")
        )
        seal_info = (
            seal
            if isinstance(seal, dict)
            else ({"value": seal} if seal is not None else {})
        )
        return resolved_id, resolved_version, seal_info, "absent"

    def _ingest_view(
        self,
        view: ShardView,
        *,
        shard_key: str,
        shard_id: str | None,
        source_version: str | None,
        origin: str | None,
        fmt: str,
        byte_size: int | None,
        file_sha: str,
        fallback_id: str,
    ) -> IngestResult:
        resolved_id, resolved_version, seal_info, seal_check = (
            self._resolve_shard_identity(
                view,
                shard_id=shard_id,
                source_version=source_version,
                fallback_id=fallback_id,
            )
        )
        records: list[ExtractedRecord] = []
        digest = hashlib.sha256()
        try:
            for seq, item in enumerate(view.records):
                record = normalize_record(item, seq, resolved_version)
                if record.source_version:
                    record.source_version = record.source_version
                records.append(record)
                digest.update(
                    f"{seq}\t{record.measurement_id}\t{record.value_key}\n".encode(
                        "utf-8"
                    )
                )
        except Exception:
            raise
        records_digest = digest.hexdigest()
        return self._ingest_normalized(
            records,
            view,
            shard_key=shard_key,
            shard_id=resolved_id,
            source_version=resolved_version,
            origin=origin,
            fmt=fmt,
            byte_size=byte_size,
            file_sha=file_sha,
            records_digest=records_digest,
            seal_info=seal_info,
            seal_check=seal_check,
        )

    def _ingest_normalized(
        self,
        records: list[ExtractedRecord],
        view: ShardView | None,
        *,
        shard_key: str,
        shard_id: str,
        source_version: str,
        origin: str | None,
        fmt: str,
        byte_size: int | None,
        file_sha: str,
        records_digest: str,
        seal_info: dict[str, Any] | None = None,
        seal_check: str = "absent",
    ) -> IngestResult:
        seal_info = seal_info or {}
        declared_digest = None
        for candidate in ("records_digest", "records_sha256", "digest", "records_hash"):
            if candidate in seal_info:
                declared_digest = str(seal_info[candidate])
                break
        if declared_digest is not None:
            seal_check = (
                "verified" if declared_digest.lower() == records_digest else "mismatch"
            )
            if seal_check == "mismatch":
                raise ShardFormatError(
                    f"sealed shard {shard_id} records digest mismatch: "
                    f"declared {declared_digest}, computed {records_digest}"
                )
        now = utc_now_iso()
        corrections_total = 0
        try:
            self.conn.execute(
                """
                INSERT INTO shards (
                    shard_key, shard_id, source_version, origin, format, byte_size,
                    sha256, records_digest, record_count, seal_info, seal_check,
                    received_at, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shard_key) DO UPDATE SET
                    record_count=excluded.record_count,
                    records_digest=excluded.records_digest,
                    seal_info=excluded.seal_info,
                    seal_check=excluded.seal_check,
                    ingested_at=excluded.ingested_at
                """,
                (
                    shard_key,
                    shard_id,
                    source_version,
                    origin,
                    fmt,
                    byte_size,
                    file_sha,
                    records_digest,
                    len(records),
                    json.dumps(seal_info, ensure_ascii=False, sort_keys=True)
                    if seal_info
                    else None,
                    seal_check,
                    now,
                    now,
                ),
            )
            batch: list[tuple[Any, ...]] = []
            for seq, record in enumerate(records):
                batch.append(
                    (
                        shard_key,
                        seq,
                        shard_id,
                        record.source_version or source_version,
                        record.measurement_id,
                        record.value_key,
                        record.sort_key,
                        record.value_json,
                        record.value_kind,
                        record.extra_json,
                        now,
                    )
                )
                for correction in record.corrections:
                    corrections_total += self._insert_correction(correction, now)
                if len(batch) >= 5000:
                    self._insert_record_batch(batch)
                    batch.clear()
            if batch:
                self._insert_record_batch(batch)
            if view is not None:
                for correction in view.corrections:
                    corrections_total += self._insert_correction(correction, now)
            self._rebuild_measurements()
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return IngestResult(
            shard_key=shard_key,
            shard_id=shard_id,
            source_version=source_version,
            path=origin,
            record_count=len(records),
            inserted=True,
            skipped_duplicate_shard=False,
            corrections_ingested=corrections_total,
            seal_check=seal_check,
        )

    def _insert_record_batch(self, batch: list[tuple[Any, ...]]) -> None:
        self.conn.executemany(
            """
            INSERT INTO raw_records (
                shard_key, seq, shard_id, source_version, measurement_id,
                value_key, sort_key, value_json, value_kind, extra_json, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shard_key, seq) DO NOTHING
            """,
            batch,
        )

    def _insert_correction(self, correction: CorrectionVoucher, now: str) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO corrections (
                correction_id, source_version, measurement_id, old_value_key,
                new_value_key, new_sort_key, new_value_json, authority, issued_at,
                voucher_json, voucher_sha256, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(correction_id) DO NOTHING
            """,
            (
                correction.correction_id,
                correction.source_version,
                correction.measurement_id,
                correction.old_value_key,
                correction.new_value_key,
                correction.new_sort_key,
                correction.new_value_json,
                correction.authority,
                correction.issued_at,
                correction.voucher_json,
                correction.voucher_sha256,
                now,
            ),
        )
        return cursor.rowcount

    def _rebuild_measurements(self) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO measurements (
                source_version, measurement_id, value_key, sort_key, value_json,
                occurrence_count, first_shard_key, first_seq, conflict,
                conflict_detail, updated_at
            )
            SELECT
                r.source_version,
                r.measurement_id,
                (SELECT r2.value_key FROM raw_records r2
                  WHERE r2.source_version = r.source_version
                    AND r2.measurement_id = r.measurement_id
                  ORDER BY r2.occurrence_id LIMIT 1),
                (SELECT r2.sort_key FROM raw_records r2
                  WHERE r2.source_version = r.source_version
                    AND r2.measurement_id = r.measurement_id
                  ORDER BY r2.occurrence_id LIMIT 1),
                (SELECT r2.value_json FROM raw_records r2
                  WHERE r2.source_version = r.source_version
                    AND r2.measurement_id = r.measurement_id
                  ORDER BY r2.occurrence_id LIMIT 1),
                COUNT(*),
                (SELECT r2.shard_key FROM raw_records r2
                  WHERE r2.source_version = r.source_version
                    AND r2.measurement_id = r.measurement_id
                  ORDER BY r2.occurrence_id LIMIT 1),
                (SELECT r2.seq FROM raw_records r2
                  WHERE r2.source_version = r.source_version
                    AND r2.measurement_id = r.measurement_id
                  ORDER BY r2.occurrence_id LIMIT 1),
                CASE WHEN COUNT(DISTINCT r.value_key) > 1 THEN 1 ELSE 0 END,
                CASE WHEN COUNT(DISTINCT r.value_key) > 1
                     THEN 'multiple distinct canonical values for one measurement id'
                     ELSE NULL END,
                ?
            FROM raw_records r
            GROUP BY r.source_version, r.measurement_id
            ON CONFLICT(source_version, measurement_id) DO UPDATE SET
                value_key = excluded.value_key,
                sort_key = excluded.sort_key,
                value_json = excluded.value_json,
                occurrence_count = excluded.occurrence_count,
                first_shard_key = excluded.first_shard_key,
                first_seq = excluded.first_seq,
                conflict = excluded.conflict,
                conflict_detail = excluded.conflict_detail,
                updated_at = excluded.updated_at
            """,
            (now,),
        )

    def source_versions(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT source_version FROM measurements ORDER BY source_version"
        ).fetchall()
        return [row["source_version"] for row in rows]

    def correction_ids(self, source_version: str | None = None) -> list[str]:
        if source_version is None:
            rows = self.conn.execute(
                "SELECT correction_id FROM corrections ORDER BY correction_id"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT correction_id FROM corrections "
                "WHERE source_version IS NULL OR source_version=? "
                "ORDER BY correction_id",
                (source_version,),
            ).fetchall()
        return [row["correction_id"] for row in rows]

    # -------------------------------------------------------------- reporting

    def coverage(self, source_version: str) -> dict[str, Any]:
        shard_rows = self.conn.execute(
            """
            SELECT shard_key, shard_id, source_version, origin, format, byte_size,
                   sha256, records_digest, record_count, seal_info, seal_check,
                   received_at, ingested_at
            FROM shards
            WHERE source_version=?
            ORDER BY shard_id, shard_key
            """,
            (source_version,),
        ).fetchall()
        raw_count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM raw_records WHERE source_version=?",
            (source_version,),
        ).fetchone()["c"]
        meas_row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(conflict), 0) AS conflicts "
            "FROM measurements WHERE source_version=?",
            (source_version,),
        ).fetchone()
        correction_count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM corrections "
            "WHERE source_version IS NULL OR source_version=?",
            (source_version,),
        ).fetchone()["c"]
        shards = []
        for row in shard_rows:
            seal_info = None
            if row["seal_info"]:
                try:
                    seal_info = json.loads(row["seal_info"])
                except json.JSONDecodeError:
                    seal_info = row["seal_info"]
            shards.append(
                {
                    "shard_id": row["shard_id"],
                    "shard_key": row["shard_key"],
                    "sha256": row["sha256"],
                    "records_digest": row["records_digest"],
                    "origin": row["origin"],
                    "format": row["format"],
                    "byte_size": row["byte_size"],
                    "record_count": row["record_count"],
                    "seal_check": row["seal_check"],
                    "seal": seal_info,
                    "received_at": row["received_at"],
                }
            )
        unique = meas_row["n"]
        return {
            "source_version": source_version,
            "shard_count": len(shards),
            "shards": shards,
            "raw_occurrences": raw_count,
            "unique_measurements": unique,
            "duplicate_submissions_collapsed": raw_count - unique,
            "duplicate_value_conflicts": meas_row["conflicts"],
            "corrections_available": correction_count,
            "source_versions_present": self.source_versions(),
        }

    def _resolve_correction_ids(
        self, corrections: Any, source_version: str
    ) -> list[str]:
        if corrections is None:
            return []
        if isinstance(corrections, str):
            if corrections == "all":
                ids = self.correction_ids(source_version)
            else:
                ids = [part.strip() for part in corrections.split(",") if part.strip()]
        else:
            ids = list(corrections)
        if not ids:
            return []
        available = set(self.correction_ids(source_version))
        missing = [cid for cid in ids if cid not in available]
        if missing:
            raise QuantileAuditError(
                f"correction voucher(s) not found for source "
                f"{source_version}: {missing}"
            )
        placeholders = ",".join("?" for _ in ids)
        target_rows = self.conn.execute(
            f"""
            SELECT c.correction_id, c.measurement_id
            FROM corrections c
            WHERE c.correction_id IN ({placeholders})
              AND (c.source_version IS NULL OR c.source_version=?)
              AND NOT EXISTS (
                  SELECT 1 FROM measurements m
                  WHERE m.source_version=? AND m.measurement_id=c.measurement_id
              )
            """,
            (*ids, source_version, source_version),
        ).fetchall()
        if target_rows:
            details = [
                f"{row['correction_id']}->{row['measurement_id']}"
                for row in target_rows
            ]
            raise CorrectionTargetNotFound(
                f"correction target measurement missing from source "
                f"{source_version}: {details}"
            )
        return sorted(ids)

    def publish(
        self,
        report_version: str,
        *,
        source_version: str = "v1",
        corrections: Any = None,
        parent_version: str | None = None,
        issued_at: str | None = None,
    ) -> dict[str, Any]:
        """Compute and freeze a global nearest-rank report for one version.

        ``corrections`` is ``None`` for the sealed original ranks, ``"all"``
        for every applicable voucher, or an explicit list of correction ids.
        Publishing an existing version with the same specification returns the
        frozen report; a different specification raises
        :class:`ReportAlreadyIssued`.
        """
        if not report_version or not isinstance(report_version, str):
            raise QuantileAuditError("report_version must be a non-empty string")
        correction_ids = self._resolve_correction_ids(corrections, source_version)
        spec = {"source_version": source_version, "correction_ids": correction_ids}
        spec_json = json.dumps(spec, sort_keys=True, ensure_ascii=False)
        correction_digest = sha256_canonical(correction_ids)

        existing = self.conn.execute(
            "SELECT spec_json, payload_json FROM reports WHERE report_version=?",
            (report_version,),
        ).fetchone()
        if existing is not None:
            if existing["spec_json"] == spec_json:
                return json.loads(existing["payload_json"])
            raise ReportAlreadyIssued(
                f"report version {report_version!r} is already issued with spec "
                f"{existing['spec_json']}; publish a new version for a "
                f"different correction set"
            )

        coverage = self.coverage(source_version)
        n_raw = coverage["raw_occurrences"]
        n_effective = coverage["unique_measurements"]
        if n_effective == 0:
            raise QuantileAuditError(
                f"no measurements ingested for source_version="
                f"{source_version!r}; nothing to publish"
            )
        ranks = quantile_ranks(n_effective)
        created_at = issued_at or utc_now_iso()

        try:
            self.conn.execute("DROP TABLE IF EXISTS temp.eff")
            self.conn.execute("DROP TABLE IF EXISTS temp.prov")
            if correction_ids:
                placeholders = ",".join("?" for _ in correction_ids)
                self.conn.execute(
                    f"""
                    CREATE TEMP TABLE eff AS
                    WITH applicable AS (
                        SELECT c.*, ROW_NUMBER() OVER (
                            PARTITION BY c.measurement_id
                            ORDER BY CASE WHEN c.issued_at IS NULL THEN 1 ELSE 0 END,
                                     c.issued_at DESC,
                                     c.received_at DESC,
                                     c.correction_id DESC
                        ) AS rn
                        FROM corrections c
                        WHERE c.correction_id IN ({placeholders})
                          AND (c.source_version IS NULL OR c.source_version = ?)
                    )
                    SELECT m.source_version AS source_version,
                           m.measurement_id AS measurement_id,
                           COALESCE(a.new_value_key, m.value_key) AS value_key,
                           COALESCE(a.new_sort_key, m.sort_key) AS sort_key,
                           COALESCE(a.new_value_json, m.value_json)
                               AS value_json,
                           m.value_key AS base_value_key,
                           a.correction_id AS correction_id,
                           m.occurrence_count AS occurrence_count
                    FROM measurements m
                    LEFT JOIN applicable a
                           ON a.measurement_id = m.measurement_id AND a.rn = 1
                    WHERE m.source_version = ?
                    """,
                    (*correction_ids, source_version, source_version),
                )
            else:
                self.conn.execute(
                    """
                    CREATE TEMP TABLE eff AS
                    SELECT source_version, measurement_id, value_key,
                           sort_key, value_json,
                           value_key AS base_value_key,
                           CAST(NULL AS TEXT) AS correction_id,
                           occurrence_count
                    FROM measurements
                    WHERE source_version=?
                    """,
                    (source_version,),
                )
            self.conn.execute(
                """
                CREATE TEMP TABLE prov AS
                SELECT r.measurement_id AS measurement_id,
                       json_group_array(json_object(
                           'shard_id', r.shard_id,
                           'shard_key', r.shard_key,
                           'seq', r.seq
                       )) AS sources_json
                FROM raw_records r
                WHERE r.source_version=?
                GROUP BY r.measurement_id
                """,
                (source_version,),
            )

            self.conn.execute(
                "DELETE FROM report_rows WHERE report_version=?", (report_version,)
            )
            read_cursor = self.conn.execute(
                """
                SELECT e.measurement_id, e.value_key, e.sort_key, e.value_json,
                       e.base_value_key, e.correction_id, e.occurrence_count,
                       p.sources_json
                FROM eff e
                LEFT JOIN prov p ON p.measurement_id = e.measurement_id
                ORDER BY e.sort_key, e.measurement_id
                """
            )
            insert_batch: list[tuple[Any, ...]] = []
            rank = 0
            rank_anchors: dict[int, tuple[bytes, str, str]] = {}
            while True:
                rows = read_cursor.fetchmany(2000)
                if not rows:
                    break
                for row in rows:
                    rank += 1
                    insert_batch.append(
                        (
                            report_version,
                            rank,
                            source_version,
                            row["measurement_id"],
                            row["value_key"],
                            row["sort_key"],
                            row["value_json"],
                            row["base_value_key"],
                            row["correction_id"],
                            row["occurrence_count"],
                            row["sources_json"],
                        )
                    )
                    if rank in ranks.values():
                        rank_anchors[rank] = (
                            row["sort_key"],
                            row["value_key"],
                            row["value_json"],
                        )
                if len(insert_batch) >= 4000:
                    self.conn.executemany(
                        """
                        INSERT INTO report_rows (
                            report_version, rank, source_version,
                            measurement_id, value_key, sort_key, value_json,
                            base_value_key, correction_id,
                            occurrence_count, provenance_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        insert_batch,
                    )
                    insert_batch.clear()
            if insert_batch:
                self.conn.executemany(
                    """
                    INSERT INTO report_rows (
                        report_version, rank, source_version, measurement_id, value_key,
                        sort_key, value_json, base_value_key, correction_id,
                        occurrence_count, provenance_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    insert_batch,
                )
            if rank != n_effective:
                raise QuantileAuditError(
                    f"roster rank count {rank} != effective measurements {n_effective}"
                )

            blocks: dict[str, Any] = {}
            for name, probability, numerator, denominator in (
                ("p50", 0.5, 1, 2),
                ("p95", 0.95, 19, 20),
            ):
                target_rank = ranks[name]
                anchor = rank_anchors[target_rank]
                blocks[name] = self._build_quantile_block(
                    report_version,
                    name,
                    probability,
                    numerator,
                    denominator,
                    n_effective,
                    target_rank,
                    anchor,
                )

            applied_corrections = []
            if correction_ids:
                corr_rows = self.conn.execute(
                    "SELECT correction_id, measurement_id, old_value_key, "
                    "new_value_key, authority, issued_at, voucher_sha256 "
                    "FROM corrections "
                    f"WHERE correction_id IN ({placeholders}) "
                    "ORDER BY correction_id",
                    correction_ids,
                ).fetchall()
                applied_corrections = [dict(row) for row in corr_rows]

            report = {
                "schema": REPORT_SCHEMA,
                "report_version": report_version,
                "parent_version": parent_version,
                "source_version": source_version,
                "issued_at": created_at,
                "rank_method": "nearest_rank",
                "rank_formula": "rank = ceil(probability * n), 1-based",
                "spec": spec,
                "n_raw_occurrences": n_raw,
                "n_effective_measurements": n_effective,
                "n_duplicate_submissions_collapsed": coverage[
                    "duplicate_submissions_collapsed"
                ],
                "n_duplicate_value_conflicts": coverage["duplicate_value_conflicts"],
                "quantiles": blocks,
                "p50": blocks["p50"],
                "p95": blocks["p95"],
                "coverage": coverage,
                "corrections_applied": applied_corrections,
            }
            core_digest = sha256_canonical(
                {key: value for key, value in report.items() if key != "integrity"}
            )
            report["integrity"] = {
                "algorithm": "sha256",
                "canonicalization": "json-sort-keys-compact",
                "report_sha256": core_digest,
                "roster_table": "report_rows",
                "roster_rows": n_effective,
            }
            payload_json = json.dumps(report, ensure_ascii=False, indent=2, default=str)
            self.conn.execute(
                """
                INSERT INTO reports (
                    report_version, source_version, spec_json, correction_digest,
                    parent_version, created_at, n_raw, n_effective, n_collapsed,
                    n_conflicts, p50_rank, p50_value_key, p50_value_json, p50_sort_key,
                    p50_below, p50_equal, p50_above, p95_rank, p95_value_key,
                    p95_value_json, p95_sort_key, p95_below, p95_equal, p95_above,
                    payload_json, report_sha256, status
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued'
                )
                """,
                (
                    report_version,
                    source_version,
                    spec_json,
                    correction_digest,
                    parent_version,
                    created_at,
                    n_raw,
                    n_effective,
                    coverage["duplicate_submissions_collapsed"],
                    coverage["duplicate_value_conflicts"],
                    blocks["p50"]["rank"],
                    blocks["p50"]["value_key"],
                    blocks["p50"]["value_json"],
                    rank_anchors[ranks["p50"]][0],
                    blocks["p50"]["count_below"],
                    blocks["p50"]["count_equal"],
                    blocks["p50"]["count_above"],
                    blocks["p95"]["rank"],
                    blocks["p95"]["value_key"],
                    blocks["p95"]["value_json"],
                    rank_anchors[ranks["p95"]][0],
                    blocks["p95"]["count_below"],
                    blocks["p95"]["count_equal"],
                    blocks["p95"]["count_above"],
                    payload_json,
                    core_digest,
                ),
            )
            self.conn.commit()
            return report
        except Exception:
            self.conn.rollback()
            raise

    def _build_quantile_block(
        self,
        report_version: str,
        name: str,
        probability: float,
        numerator: int,
        denominator: int,
        n_total: int,
        rank: int,
        anchor: tuple[bytes, str, str],
    ) -> dict[str, Any]:
        sort_key, value_key, value_json = anchor
        below = self.conn.execute(
            "SELECT COUNT(*) AS c FROM report_rows "
            "WHERE report_version=? AND sort_key < ?",
            (report_version, sort_key),
        ).fetchone()["c"]
        equal = self.conn.execute(
            "SELECT COUNT(*) AS c FROM report_rows "
            "WHERE report_version=? AND sort_key = ?",
            (report_version, sort_key),
        ).fetchone()["c"]
        above = n_total - below - equal
        tie_rows = self.conn.execute(
            """
            SELECT measurement_id, value_json, correction_id,
                   occurrence_count, provenance_json
            FROM report_rows
            WHERE report_version=? AND sort_key=?
            ORDER BY measurement_id
            """,
            (report_version, sort_key),
        )
        inline_detail = equal <= TIE_INLINE_LIMIT
        tie_members: list[dict[str, Any]] = []
        shard_counter: Counter[str] = Counter()
        tie_seen = 0
        for row in tie_rows:
            tie_seen += 1
            sources = []
            if row["provenance_json"]:
                try:
                    sources = json.loads(row["provenance_json"])
                except json.JSONDecodeError:
                    sources = []
            source_shards = sorted(
                {
                    str(source.get("shard_id"))
                    for source in sources
                    if source.get("shard_id")
                }
            )
            for shard_id in source_shards:
                shard_counter[shard_id] += 1
            if inline_detail:
                tie_members.append(
                    {
                        "measurement_id": row["measurement_id"],
                        "value": json.loads(row["value_json"]),
                        "correction_id": row["correction_id"],
                        "submission_count": row["occurrence_count"],
                        "source_shards": source_shards,
                    }
                )
        if tie_seen != equal:
            raise QuantileAuditError(
                f"tie row count {tie_seen} disagrees with equal count "
                f"{equal} for {name}"
            )
        return {
            "quantile": name.upper(),
            "probability": probability,
            "probability_fraction": [numerator, denominator],
            "n_total": n_total,
            "rank": rank,
            "rank_one_based": rank,
            "value": json.loads(value_json),
            "value_json": value_json,
            "value_key": value_key,
            "count_below": below,
            "count_equal": equal,
            "count_above": above,
            "counts": {"below": below, "equal": equal, "above": above},
            "tie_rank_start": below + 1,
            "tie_rank_end": below + equal,
            "tie_member_count": equal,
            "tie_members": tie_members,
            "tie_members_inline": inline_detail,
            "tie_inline_limit": TIE_INLINE_LIMIT,
            "tie_detail": {
                "storage": "report_rows table and roster export",
                "lookup": (
                    "SELECT * FROM report_rows "
                    f"WHERE report_version={report_version!r} "
                    f"AND value_key={value_key!r} ORDER BY rank"
                ),
                "roster_files": [
                    f"roster_{report_version}.csv",
                    f"roster_{report_version}.jsonl",
                ],
            },
            "tie_sources": {
                "by_shard": dict(sorted(shard_counter.items())),
                "shard_count": len(shard_counter),
            },
        }

    def get_report(self, report_version: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT payload_json FROM reports WHERE report_version=?", (report_version,)
        ).fetchone()
        if row is None:
            raise QuantileAuditError(f"no issued report version {report_version!r}")
        return json.loads(row["payload_json"])

    def list_reports(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT report_version, source_version, created_at, n_effective,
                   p50_value_key, p50_rank, p95_value_key,
                   p95_rank, report_sha256, status
            FROM reports ORDER BY rowid
            """
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- verification

    def verify_report(self, report_version: str) -> dict[str, Any]:
        """Recompute a frozen report from its roster and check its digest."""
        row = self.conn.execute(
            "SELECT payload_json, report_sha256 FROM reports WHERE report_version=?",
            (report_version,),
        ).fetchone()
        if row is None:
            raise QuantileAuditError(f"no issued report version {report_version!r}")
        payload = json.loads(row["payload_json"])
        integrity = payload.get("integrity", {})
        stored_digest = integrity.get("report_sha256")
        core = {key: value for key, value in payload.items() if key != "integrity"}
        recomputed_digest = sha256_canonical(core)
        checks: list[dict[str, Any]] = [
            {
                "name": "payload_digest",
                "ok": recomputed_digest == stored_digest == row["report_sha256"],
                "expected": row["report_sha256"],
                "recomputed": recomputed_digest,
            }
        ]

        roster_count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM report_rows WHERE report_version=?",
            (report_version,),
        ).fetchone()["c"]
        checks.append(
            {
                "name": "roster_count",
                "ok": roster_count == payload["n_effective_measurements"],
                "expected": payload["n_effective_measurements"],
                "recomputed": roster_count,
            }
        )

        ordering_ok = True
        ordering_detail = None
        previous_key: bytes | None = None
        previous_mid = ""
        expected_rank = 0
        order_cursor = self.conn.execute(
            """
            SELECT rank, sort_key, measurement_id FROM report_rows
            WHERE report_version=? ORDER BY rank
            """,
            (report_version,),
        )
        for item in order_cursor:
            expected_rank += 1
            if item["rank"] != expected_rank:
                ordering_ok = False
                ordering_detail = (
                    f"rank gap at position {expected_rank}: stored {item['rank']}"
                )
                break
            current_tuple = (item["sort_key"], item["measurement_id"])
            if previous_key is not None and current_tuple < (
                previous_key,
                previous_mid,
            ):
                ordering_ok = False
                ordering_detail = f"roster not sorted at rank {expected_rank}"
                break
            previous_key, previous_mid = item["sort_key"], item["measurement_id"]
        checks.append(
            {"name": "roster_order", "ok": ordering_ok, "detail": ordering_detail}
        )

        recomputed_quantiles: dict[str, Any] = {}
        for name in ("p50", "p95"):
            block = payload["quantiles"][name]
            rank = block["rank"]
            anchor = self.conn.execute(
                "SELECT value_key, sort_key, value_json FROM report_rows "
                "WHERE report_version=? AND rank=?",
                (report_version, rank),
            ).fetchone()
            if anchor is None:
                checks.append({"name": f"{name}_rank_row", "ok": False, "rank": rank})
                continue
            below = self.conn.execute(
                "SELECT COUNT(*) AS c FROM report_rows "
                "WHERE report_version=? AND sort_key < ?",
                (report_version, anchor["sort_key"]),
            ).fetchone()["c"]
            equal = self.conn.execute(
                "SELECT COUNT(*) AS c FROM report_rows "
                "WHERE report_version=? AND sort_key = ?",
                (report_version, anchor["sort_key"]),
            ).fetchone()["c"]
            above = roster_count - below - equal
            counts_ok = (
                anchor["value_key"] == block["value_key"]
                and below == block["count_below"]
                and equal == block["count_equal"]
                and above == block["count_above"]
            )
            tie_count = self.conn.execute(
                "SELECT COUNT(*) AS c FROM report_rows "
                "WHERE report_version=? AND sort_key=?",
                (report_version, anchor["sort_key"]),
            ).fetchone()["c"]
            tie_ok = tie_count == block["tie_member_count"]
            checks.append(
                {
                    "name": f"{name}_rank_and_counts",
                    "ok": counts_ok and tie_ok,
                    "expected": {
                        "value_key": block["value_key"],
                        "below": block["count_below"],
                        "equal": block["count_equal"],
                        "above": block["count_above"],
                    },
                    "recomputed": {
                        "value_key": anchor["value_key"],
                        "below": below,
                        "equal": equal,
                        "above": above,
                    },
                }
            )
            recomputed_quantiles[name] = {
                "rank": rank,
                "value": json.loads(anchor["value_json"]),
                "value_key": anchor["value_key"],
                "count_below": below,
                "count_equal": equal,
                "count_above": above,
            }

        verified = all(check["ok"] for check in checks)
        result = {
            "verified": verified,
            "report_version": report_version,
            "report_sha256": row["report_sha256"],
            "checks": checks,
            "recomputed_quantiles": recomputed_quantiles,
        }
        if not verified:
            failed = [check["name"] for check in checks if not check["ok"]]
            raise ReportVerificationError(
                f"report {report_version!r} verification failed: "
                f"{failed}; details={result}"
            )
        return result

    # ----------------------------------------------------------------- export

    def export_report(self, report_version: str, out_path: str | Path) -> Path:
        report = self.get_report(report_version)
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return out

    def export_roster(
        self, report_version: str, out_path: str | Path, fmt: str = "jsonl"
    ) -> Path:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        if fmt not in {"jsonl", "csv"}:
            raise QuantileAuditError(
                f"unsupported roster format {fmt!r}; use 'jsonl' or 'csv'"
            )
        cursor = self.conn.execute(
            """
            SELECT rank, source_version, measurement_id, value_key, value_json,
                   base_value_key, correction_id, occurrence_count, provenance_json
            FROM report_rows WHERE report_version=? ORDER BY rank
            """,
            (report_version,),
        )
        if fmt == "jsonl":
            with out.open("w", encoding="utf-8") as handle:
                for row in cursor:
                    record = dict(row)
                    record["value"] = json.loads(record.pop("value_json"))
                    if record.get("provenance_json"):
                        record["provenance"] = json.loads(record.pop("provenance_json"))
                    else:
                        record.pop("provenance_json", None)
                    handle.write(
                        json.dumps(record, ensure_ascii=False, default=str) + "\n"
                    )
        else:
            with out.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    [
                        "rank",
                        "source_version",
                        "measurement_id",
                        "value",
                        "value_key",
                        "base_value_key",
                        "correction_id",
                        "submission_count",
                        "source_shards",
                    ]
                )
                for row in cursor:
                    sources = []
                    if row["provenance_json"]:
                        try:
                            sources = json.loads(row["provenance_json"])
                        except json.JSONDecodeError:
                            sources = []
                    source_shards = ";".join(
                        sorted(
                            {
                                str(source.get("shard_id"))
                                for source in sources
                                if source.get("shard_id")
                            }
                        )
                    )
                    writer.writerow(
                        [
                            row["rank"],
                            row["source_version"],
                            row["measurement_id"],
                            json.loads(row["value_json"]),
                            row["value_key"],
                            row["base_value_key"],
                            row["correction_id"] or "",
                            row["occurrence_count"],
                            source_shards,
                        ]
                    )
        return out

    def export_raw_records(self, out_path: str | Path) -> Path:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        cursor = self.conn.execute(
            """
            SELECT occurrence_id, shard_key, seq, shard_id, source_version,
                   measurement_id, value_key, value_json, value_kind,
                   extra_json, ingested_at
            FROM raw_records ORDER BY occurrence_id
            """
        )
        with out.open("w", encoding="utf-8") as handle:
            for row in cursor:
                record = dict(row)
                record["value"] = json.loads(record.pop("value_json"))
                if record.get("extra_json"):
                    record["extra"] = json.loads(record.pop("extra_json"))
                else:
                    record.pop("extra_json", None)
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        return out

    def export_details(
        self, report_version: str, out_dir: str | Path
    ) -> dict[str, Any]:
        out_directory = Path(out_dir)
        out_directory.mkdir(parents=True, exist_ok=True)
        report_path = self.export_report(
            report_version, out_directory / f"report_{report_version}.json"
        )
        roster_jsonl = self.export_roster(
            report_version, out_directory / f"roster_{report_version}.jsonl", "jsonl"
        )
        roster_csv = self.export_roster(
            report_version, out_directory / f"roster_{report_version}.csv", "csv"
        )
        raw_path = self.export_raw_records(out_directory / "raw_records.jsonl")
        shard_rows = [
            dict(row)
            for row in self.conn.execute("SELECT * FROM shards ORDER BY shard_id")
        ]
        correction_rows = [
            dict(row)
            for row in self.conn.execute(
                "SELECT * FROM corrections ORDER BY correction_id"
            )
        ]
        coverage = self.coverage(self.get_report(report_version)["source_version"])
        (out_directory / "coverage.json").write_text(
            json.dumps(coverage, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        (out_directory / "shards.json").write_text(
            json.dumps(
                shard_rows, ensure_ascii=False, indent=2, default=bytes_repr_default
            ),
            encoding="utf-8",
        )
        (out_directory / "corrections.json").write_text(
            json.dumps(
                correction_rows,
                ensure_ascii=False,
                indent=2,
                default=bytes_repr_default,
            ),
            encoding="utf-8",
        )
        verification = self.verify_report(report_version)
        (out_directory / f"verify_{report_version}.json").write_text(
            json.dumps(verification, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return {
            "out_dir": str(out_directory),
            "report": str(report_path),
            "roster_jsonl": str(roster_jsonl),
            "roster_csv": str(roster_csv),
            "raw_records": str(raw_path),
            "verified": verification["verified"],
        }


def bytes_repr_default(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return str(value)


# === PART 6: demo dataset, pipeline facade, CLI ===


DEMO_EXPECTED = {
    "source_version": "v1",
    "unique_measurements": 200,
    "zero_measurements": 104,
    "positive_measurements": 96,
    "raw_occurrences": 216,
    "shard_counts": [150, 20, 18, 12, 8, 8],
    "v1": {
        "p50": {
            "rank": 100,
            "value_key": "0",
            "count_below": 0,
            "count_equal": 104,
            "count_above": 96,
        },
        "p95": {
            "rank": 190,
            "value_key": "86",
            "count_below": 189,
            "count_equal": 1,
            "count_above": 10,
        },
    },
    "v2_with_correction": {
        "p50": {
            "rank": 100,
            "value_key": "0",
            "count_below": 0,
            "count_equal": 104,
            "count_above": 96,
        },
        "p95": {
            "rank": 190,
            "value_key": "87",
            "count_below": 189,
            "count_equal": 1,
            "count_above": 10,
        },
    },
}


def write_demo_dataset(out_dir: str | Path, *, seed: int = 20261210) -> dict[str, Any]:
    """Create a sealed Joblib shard dataset exercising every guarantee.

    The dataset has 200 unique measurements: 104 distinct zero readings (the
    P50 rank 100 falls inside the duplicate-zero block) and 96 positive
    readings 1..96 (the P95 rank 190 lands on value 86).  Six shards with
    record counts 150/20/18/12/8/8 differ by roughly 19x.  Twelve zero
    measurements and four positive measurements are re-submitted as extra
    occurrences, and two original shard files are copied byte-for-byte into
    ``resend/``.  One formal correction moves measurement ``M-P-085`` from 86
    to 1000, changing the v2 P95 from 86 to 87.
    """
    import random

    import joblib

    out = Path(out_dir)
    shards_dir = out / "shards"
    resend_dir = out / "resend"
    corrections_dir = out / "corrections"
    shards_dir.mkdir(parents=True, exist_ok=True)
    resend_dir.mkdir(parents=True, exist_ok=True)
    corrections_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    canonical: list[dict[str, Any]] = []
    for index in range(104):
        canonical.append(
            {
                "measurement_id": f"M-Z-{index:03d}",
                "value": 0,
                "source_version": "v1",
                "unit": "ms",
                "submitted_at": (
                    f"2026-12-0{1 + index % 9}T08:{index % 60:02d}:00+08:00"
                ),
            }
        )
    for index in range(96):
        canonical.append(
            {
                "measurement_id": f"M-P-{index:03d}",
                "value": index + 1,
                "source_version": "v1",
                "unit": "ms",
                "submitted_at": (
                    f"2026-12-0{1 + index % 9}T09:{index % 60:02d}:00+08:00"
                ),
            }
        )

    duplicate_ids = [f"M-Z-{index:03d}" for index in range(12)] + [
        f"M-P-{index:03d}" for index in (0, 17, 42, 95)
    ]
    by_id = {record["measurement_id"]: record for record in canonical}
    extra_occurrences = [
        dict(by_id[measurement_id], resubmission=True)
        for measurement_id in duplicate_ids
    ]
    raw_records = canonical + extra_occurrences
    rng.shuffle(raw_records)

    sizes = DEMO_EXPECTED["shard_counts"]
    if sum(sizes) != len(raw_records):
        raise RuntimeError("demo shard sizes do not match generated record count")
    shard_paths: list[Path] = []
    offset = 0
    for shard_index, size in enumerate(sizes):
        chunk = raw_records[offset : offset + size]
        offset += size
        envelope = {
            "shard_id": f"DEMO-SHARD-{shard_index:02d}",
            "source_version": "v1",
            "seal": {
                "seal_id": f"DEMO-SEAL-{shard_index:02d}",
                "algorithm": "canonical-records-sha256-reference",
                "sealed_by": "gsb-measurement-quality",
                "note": (
                    "sealed original Joblib shard with measurement ids "
                    "and source version"
                ),
            },
            "records": chunk,
        }
        path = shards_dir / f"shard-{shard_index:02d}.joblib"
        joblib.dump(envelope, str(path))
        shard_paths.append(path)

    for index in (0, 3):
        destination = resend_dir / shard_paths[index].name
        destination.write_bytes(shard_paths[index].read_bytes())

    correction = {
        "correction_id": "CORR-DEMO-0001",
        "source_version": "v1",
        "measurement_id": "M-P-085",
        "old_value": 86,
        "new_value": 1000,
        "authority": "GSB Measurement Standards Office",
        "issued_at": "2026-12-10T12:00:00+00:00",
        "reason": (
            "Formal correction voucher: sealed reading 86 was "
            "mis-transcribed; authoritative value 1000."
        ),
        "proof": {
            "algorithm": "sha256",
            "voucher_registry": "gsb-correction-ledger",
            "note": (
                "Official correction credential retained alongside "
                "the sealed original shard."
            ),
        },
    }
    correction_path = corrections_dir / "CORR-DEMO-0001.json"
    correction_path.write_text(
        json.dumps(correction, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "expected.json").write_text(
        json.dumps(DEMO_EXPECTED, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "out_dir": str(out),
        "shards_dir": str(shards_dir),
        "resend_dir": str(resend_dir),
        "corrections_dir": str(corrections_dir),
        "expected": DEMO_EXPECTED,
    }


def peak_rss_mib() -> float | None:
    """Best-effort peak resident set size of the current process in MiB."""
    try:
        import resource

        max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return round(max_rss / (1024 * 1024), 2)
        return round(max_rss / 1024, 2)
    except Exception:
        try:
            import psutil

            return round(psutil.Process().memory_info().rss / (1024 * 1024), 2)
        except Exception:
            return None


def compact_report(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": report.get("schema"),
        "report_version": report["report_version"],
        "parent_version": report.get("parent_version"),
        "source_version": report["source_version"],
        "issued_at": report["issued_at"],
        "n_raw_occurrences": report["n_raw_occurrences"],
        "n_effective_measurements": report["n_effective_measurements"],
        "n_duplicate_submissions_collapsed": report[
            "n_duplicate_submissions_collapsed"
        ],
        "p50": _compact_block(report["p50"]),
        "p95": _compact_block(report["p95"]),
        "report_sha256": report["integrity"]["report_sha256"],
    }


def _compact_block(block: dict[str, Any]) -> dict[str, Any]:
    return {
        "probability": block["probability"],
        "rank": block["rank"],
        "value": block["value"],
        "value_key": block["value_key"],
        "count_below": block["count_below"],
        "count_equal": block["count_equal"],
        "count_above": block["count_above"],
        "tie_rank_start": block["tie_rank_start"],
        "tie_rank_end": block["tie_rank_end"],
        "tie_sources": block["tie_sources"],
    }


def run_pipeline(
    *,
    state_dir: str | Path,
    shard_inputs: Sequence[str | Path],
    correction_inputs: Sequence[str | Path] | None = None,
    version_specs: Sequence[tuple[str, Any]] = (("v1", None), ("v2", "all")),
    source_version: str = "v1",
    export_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Ingest shard paths, apply corrections and publish/verify versions."""
    ledger = AuditLedger(state_dir)
    ingest_results: list[dict[str, Any]] = []
    try:
        for shard_input in shard_inputs:
            path = Path(shard_input)
            if path.is_dir():
                ingest_results.extend(
                    result.to_dict()
                    for result in ledger.ingest_directory(
                        path, source_version=source_version
                    )
                )
            elif path.is_file():
                ingest_results.append(
                    ledger.ingest_file(path, source_version=source_version).to_dict()
                )
            else:
                raise ShardFormatError(f"shard input not found: {path}")
        corrections_ingested = 0
        if correction_inputs:
            for correction_input in correction_inputs:
                corrections_ingested += ledger.ingest_corrections(correction_input)

        reports: dict[str, Any] = {}
        verifications: dict[str, Any] = {}
        for version, correction_spec in version_specs:
            report = ledger.publish(
                version,
                source_version=source_version,
                corrections=correction_spec,
            )
            reports[version] = compact_report(report)
            verifications[version] = ledger.verify_report(version)

        exports: dict[str, Any] = {}
        if export_dir is not None:
            export_root = Path(export_dir)
            for version in reports:
                exports[version] = ledger.export_details(version, export_root / version)
        summary = {
            "state_dir": str(ledger.db_path.parent),
            "shard_inputs": [str(path) for path in shard_inputs],
            "ingest": ingest_results,
            "ingest_errors": [item for item in ingest_results if item.get("error")],
            "corrections_ingested": corrections_ingested,
            "versions": reports,
            "verifications": {
                version: {
                    "verified": verification["verified"],
                    "report_sha256": verification["report_sha256"],
                }
                for version, verification in verifications.items()
            },
            "exports": exports,
            "peak_rss_mib": peak_rss_mib(),
        }
        return summary
    finally:
        ledger.close()


def run_quantile_audit(
    shards: Sequence[Any],
    *,
    corrections: Any = None,
    state_dir: str | Path | None = None,
    version_specs: Sequence[tuple[str, Any]] = (("v1", None),),
    source_version: str = "v1",
    export_dir: str | Path | None = None,
) -> dict[str, Any]:
    """One-shot facade for in-memory shard objects or paths.

    Returns the frozen report dictionaries (full tie details), verification
    results and the ledger directory, which can be reopened with
    :class:`AuditLedger` for independent reconciliation.
    """
    own_state = state_dir is None
    ledger = AuditLedger(
        state_dir or Path(tempfile.mkdtemp(prefix="joblib-quantile-audit-"))
    )
    try:
        ingest_summary: list[dict[str, Any]] = []
        for shard in shards:
            if isinstance(shard, (str, os.PathLike)):
                path = Path(shard)
                if path.is_dir():
                    ingest_summary.extend(
                        result.to_dict()
                        for result in ledger.ingest_directory(
                            path, source_version=source_version
                        )
                    )
                else:
                    ingest_summary.append(
                        ledger.ingest_file(
                            path, source_version=source_version
                        ).to_dict()
                    )
            else:
                ingest_summary.append(
                    ledger.ingest_object(shard, source_version=source_version).to_dict()
                )
        corrections_count = 0
        if corrections is not None:
            if isinstance(corrections, (str, os.PathLike)):
                corrections_count = ledger.ingest_corrections(corrections)
            else:
                corrections_count = ledger.ingest_corrections_object(corrections)
        reports: dict[str, dict[str, Any]] = {}
        verifications: dict[str, dict[str, Any]] = {}
        for version, correction_spec in version_specs:
            reports[version] = ledger.publish(
                version, source_version=source_version, corrections=correction_spec
            )
            verifications[version] = ledger.verify_report(version)
        exports = {}
        if export_dir is not None:
            for version in reports:
                exports[version] = ledger.export_details(
                    version, Path(export_dir) / version
                )
        return {
            "state_dir": str(ledger.db_path.parent),
            "own_state": own_state,
            "ingest": ingest_summary,
            "corrections_ingested": corrections_count,
            "reports": reports,
            "verifications": verifications,
            "exports": exports,
        }
    finally:
        ledger.close()


def _parse_version_specs(text: str) -> list[tuple[str, Any]]:
    specs: list[tuple[str, Any]] = []
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            raise QuantileAuditError(
                f"invalid version spec {chunk!r}; expected 'version=none|all|id,id'"
            )
        version, spec_text = chunk.split("=", 1)
        version = version.strip()
        spec_text = spec_text.strip()
        if spec_text == "none":
            spec: Any = None
        elif spec_text == "all":
            spec = "all"
        else:
            spec = [part.strip() for part in spec_text.split(",") if part.strip()]
        specs.append((version, spec))
    if not specs:
        raise QuantileAuditError("at least one version spec is required")
    return specs


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m joblib.quantile_audit",
        description="Global exact nearest-rank P50/P95 audit for sealed Joblib shards.",
    )
    parser.add_argument(
        "--state",
        default=os.environ.get("QUANTILE_AUDIT_STATE", "quantile_audit_state"),
        help="SQLite ledger directory (default: ./quantile_audit_state)",
    )
    state_parent = argparse.ArgumentParser(add_help=False)
    state_parent.add_argument(
        "--state",
        default=argparse.SUPPRESS,
        help="SQLite ledger directory (may be passed before or after the subcommand)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_subparser(name: str, *, help: str) -> argparse.ArgumentParser:
        return subparsers.add_parser(name, parents=[state_parent], help=help)

    ingest_parser = add_subparser("ingest", help="ingest shard files or directories")
    ingest_parser.add_argument(
        "--input", required=True, nargs="+", help="shard files/directories"
    )
    ingest_parser.add_argument("--source-version", default="v1")

    corrections_parser = add_subparser("corrections", help="ingest correction vouchers")
    corrections_parser.add_argument(
        "--input", required=True, help="voucher file or directory"
    )

    publish_parser = add_subparser(
        "publish", help="publish (or return) a report version"
    )
    publish_parser.add_argument("--version", required=True)
    publish_parser.add_argument("--source-version", default="v1")
    publish_parser.add_argument(
        "--corrections",
        default="none",
        help="none, all, or comma-separated correction ids",
    )
    publish_parser.add_argument(
        "--export", default=None, help="optional export directory"
    )

    verify_parser = add_subparser("verify", help="re-audit an issued report")
    verify_parser.add_argument("--version", required=True)

    export_parser = add_subparser(
        "export", help="export report, roster and raw details"
    )
    export_parser.add_argument("--version", required=True)
    export_parser.add_argument("--out", required=True)

    coverage_parser = add_subparser("coverage", help="show ledger coverage")
    coverage_parser.add_argument("--source-version", default="v1")

    run_parser = add_subparser(
        "run", help="one-shot ingest + publish v1/v2 + verify + export"
    )
    run_parser.add_argument("--shards", required=True, nargs="+")
    run_parser.add_argument("--corrections", nargs="*", default=None)
    run_parser.add_argument("--versions", default="v1=none;v2=all")
    run_parser.add_argument("--source-version", default="v1")
    run_parser.add_argument("--export", default=None)

    demo_parser = add_subparser(
        "demo", help="generate the built-in story dataset and run it"
    )
    demo_parser.add_argument("--out", default="quantile_audit_demo")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            manifest = write_demo_dataset(args.out)
            summary = run_pipeline(
                state_dir=Path(args.out) / "state",
                shard_inputs=[manifest["shards_dir"], manifest["resend_dir"]],
                correction_inputs=[manifest["corrections_dir"]],
                version_specs=[("v1", None), ("v2", "all")],
                export_dir=Path(args.out) / "export",
            )
            summary["demo_manifest"] = manifest
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
            return (
                0
                if not summary["ingest_errors"]
                and all(item["verified"] for item in summary["verifications"].values())
                else 2
            )

        if args.command == "run":
            specs = _parse_version_specs(args.versions)
            summary = run_pipeline(
                state_dir=args.state,
                shard_inputs=args.shards,
                correction_inputs=args.corrections,
                version_specs=specs,
                source_version=args.source_version,
                export_dir=args.export or (Path(args.state) / "export"),
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
            return (
                0
                if not summary["ingest_errors"]
                and all(item["verified"] for item in summary["verifications"].values())
                else 2
            )

        with AuditLedger(args.state) as ledger:
            if args.command == "ingest":
                results = []
                for input_path in args.input:
                    path = Path(input_path)
                    if path.is_dir():
                        results.extend(
                            r.to_dict()
                            for r in ledger.ingest_directory(
                                path, source_version=args.source_version
                            )
                        )
                    else:
                        results.append(
                            ledger.ingest_file(
                                path, source_version=args.source_version
                            ).to_dict()
                        )
                print(
                    json.dumps(
                        {"ingest": results, "peak_rss_mib": peak_rss_mib()},
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0 if not any(r.get("error") for r in results) else 2

            if args.command == "corrections":
                count = ledger.ingest_corrections(args.input)
                print(json.dumps({"corrections_ingested": count}))
                return 0

            if args.command == "coverage":
                print(
                    json.dumps(
                        ledger.coverage(args.source_version),
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0

            if args.command == "publish":
                correction_spec: Any = (
                    None
                    if args.corrections == "none"
                    else (
                        "all"
                        if args.corrections == "all"
                        else [
                            part.strip()
                            for part in args.corrections.split(",")
                            if part.strip()
                        ]
                    )
                )
                report = ledger.publish(
                    args.version,
                    source_version=args.source_version,
                    corrections=correction_spec,
                )
                verification = ledger.verify_report(args.version)
                exported = (
                    ledger.export_details(args.version, args.export)
                    if args.export
                    else None
                )
                print(
                    json.dumps(
                        {
                            "report": compact_report(report),
                            "verification": {
                                "verified": verification["verified"],
                                "report_sha256": verification["report_sha256"],
                            },
                            "export": exported,
                            "peak_rss_mib": peak_rss_mib(),
                        },
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0

            if args.command == "verify":
                result = ledger.verify_report(args.version)
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
                return 0

            if args.command == "export":
                result = ledger.export_details(args.version, args.out)
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
                return 0

        parser.error(f"unknown command {args.command}")
        return 2
    except ReportVerificationError as exc:
        print(f"VERIFICATION FAILED: {exc}", file=sys.stderr)
        return 3
    except QuantileAuditError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
