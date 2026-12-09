"""Deterministic measurement corpus and BSON volume writer.

The corpus embeds the exact incidents from the handoff review as fixed
``SPEC-*`` occurrences:

* two Decimal128 readings on opposite sides of the ``100`` boundary that the
  plain-JSON float normalisation collapses to the same ``100.0``;
* the same display value ``42`` carried by int32, int64, Decimal128 and
  double;
* int64 values around 2**53 that collide after float coercion;
* negative zero as double and Decimal128, explicit null, unreported values;
* historical display receipts only (no original BSON type evidence).

The remaining occurrences are generated from a seeded RNG so that a
``100_000``-row mixed corpus is reproducible and can be split into volumes or
re-ordered without changing the audit result.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import TYPE_CHECKING, Any

import bson
from bson.decimal128 import Decimal128
from bson.int64 import Int64

from .bson_wire import write_bson_volume
from .model import OriginalKind, SourceSpec

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

DEFAULT_SEED = 20261209
DEFAULT_TOTAL = 100_000
MEASUREMENT_FIELD = "temperature_c"
RECEIPT_FIELD = "receipt_display"
EVIDENCE_MARKER = "evidence_class"
RECEIPT_EVIDENCE = "display_receipt"


def spec(
    occurrence_id: str,
    kind: OriginalKind,
    token: str | None = None,
    *,
    device_id: str = "DEV-UNKNOWN",
    receipt_text: str | None = None,
    note: str = "",
    field: str = MEASUREMENT_FIELD,
) -> SourceSpec:
    return SourceSpec(
        occurrence_id=occurrence_id,
        device_id=device_id,
        field=field,
        kind=kind,
        token=token,
        receipt_text=receipt_text,
        note=note,
    )


def curated_specs() -> list[SourceSpec]:
    """Return the fixed incident / edge-case set (24 occurrences)."""
    return [
        # --- The boundary collision from the incident report ---
        spec(
            "SPEC-BND-LOW",
            OriginalKind.BSON_DECIMAL128,
            "99.99999999999999999999999999",
            device_id="DEV-BOUND-1",
            note="边界下侧 Decimal128 原件：精确值 < 100，应接纳",
        ),
        spec(
            "SPEC-BND-HIGH",
            OriginalKind.BSON_DECIMAL128,
            "100.00000000000000000000000001",
            device_id="DEV-BOUND-2",
            note="边界上侧 Decimal128 原件：精确值 > 100，应拒收/告警",
        ),
        # --- Same displayed number from three (four) BSON numeric types ---
        spec(
            "SPEC-T42-I32",
            OriginalKind.BSON_INT32,
            "42",
            device_id="DEV-TYPE-1",
            note="显示 42 的 BSON int32",
        ),
        spec(
            "SPEC-T42-I64",
            OriginalKind.BSON_INT64,
            "42",
            device_id="DEV-TYPE-2",
            note="显示 42 的 BSON int64",
        ),
        spec(
            "SPEC-T42-DEC",
            OriginalKind.BSON_DECIMAL128,
            "42",
            device_id="DEV-TYPE-3",
            note="显示 42 的 Decimal128",
        ),
        spec(
            "SPEC-T42-DBL",
            OriginalKind.BSON_DOUBLE,
            "42.0",
            device_id="DEV-TYPE-4",
            note="显示 42.0 的 BSON double",
        ),
        # --- int64 precision collision around 2**53 ---
        spec(
            "SPEC-BIG-I64-A",
            OriginalKind.BSON_INT64,
            "9007199254740992",
            device_id="DEV-BIG-1",
            note="2^53，float64 可精确表示",
        ),
        spec(
            "SPEC-BIG-I64-B",
            OriginalKind.BSON_INT64,
            "9007199254740993",
            device_id="DEV-BIG-2",
            note="2^53+1，转 float64 后与 2^53 同值",
        ),
        # --- Negative zero / positive zero ---
        spec(
            "SPEC-NEG0-DBL",
            OriginalKind.BSON_DOUBLE,
            "-0.0",
            device_id="DEV-ZERO-1",
            note="double 负零，符号位必须保留",
        ),
        spec(
            "SPEC-POS0-DBL",
            OriginalKind.BSON_DOUBLE,
            "0.0",
            device_id="DEV-ZERO-2",
            note="double 正零",
        ),
        spec(
            "SPEC-NEG0-DEC",
            OriginalKind.BSON_DECIMAL128,
            "-0",
            device_id="DEV-ZERO-3",
            note="Decimal128 负零",
        ),
        # --- Boundary doubles that must stay distinct ---
        spec(
            "SPEC-DBL-BND-LOW",
            OriginalKind.BSON_DOUBLE,
            "99.99999999999999",
            device_id="DEV-BOUND-3",
            note="贴近上界的 double（仍 < 100）",
        ),
        spec(
            "SPEC-DBL-BND-HIGH",
            OriginalKind.BSON_DOUBLE,
            "100.00000000000001",
            device_id="DEV-BOUND-4",
            note="贴近上界的 double（仍 > 100）",
        ),
        # --- Integer boundary points ---
        spec("SPEC-I32-BND-LOW", OriginalKind.BSON_INT32, "99", device_id="DEV-BOUND-5"),
        spec("SPEC-I32-BND-HIGH", OriginalKind.BSON_INT32, "100", device_id="DEV-BOUND-6"),
        # --- int64 extremes ---
        spec(
            "SPEC-I64-MIN",
            OriginalKind.BSON_INT64,
            "-9223372036854775808",
            device_id="DEV-EXTREME-1",
        ),
        spec(
            "SPEC-I64-MAX",
            OriginalKind.BSON_INT64,
            "9223372036854775807",
            device_id="DEV-EXTREME-2",
        ),
        # --- High precision Decimal128 ---
        spec(
            "SPEC-DEC-HIPREC",
            OriginalKind.BSON_DECIMAL128,
            "1.2345678901234567890123456789",
            device_id="DEV-DEC-1",
        ),
        # --- Explicit null vs unreported ---
        spec(
            "SPEC-NULL",
            OriginalKind.BSON_NULL,
            device_id="DEV-NULL-1",
            note="明确空值：设备上报了 null",
        ),
        spec(
            "SPEC-MISSING",
            OriginalKind.NOT_REPORTED,
            device_id="DEV-MISS-1",
            note="没上报：文档中没有 reading 字段",
        ),
        # --- Historical display receipts only (evidence retained, unverified) ---
        spec(
            "SPEC-RECEIPT-OK",
            OriginalKind.DISPLAY_RECEIPT,
            receipt_text="设备回条 T-8812 2026-12-01T08:00:00Z 读数=98.60 ℃ 状态=正常",
            device_id="DEV-HIST-1",
            note="历史件：仅有显示回条，无原始 BSON 类型证据",
        ),
        spec(
            "SPEC-RECEIPT-BND",
            OriginalKind.DISPLAY_RECEIPT,
            receipt_text="回条 #R-009 2026-11-30 17:42 读数 99.99999999999999999999999999 "
            "（仅显示回条，无原始 BSON）",
            device_id="DEV-HIST-2",
            note="回条显示与 SPEC-BND-LOW 同形，但证据等级仅为显示回条",
        ),
        spec(
            "SPEC-RECEIPT-NONUM",
            OriginalKind.DISPLAY_RECEIPT,
            receipt_text="回条 #R-010 读数缺失（仪表无显示，未上报数值）",
            device_id="DEV-HIST-3",
            note="回条中没有可解析数字",
        ),
        spec(
            "SPEC-RECEIPT-NEG0",
            OriginalKind.DISPLAY_RECEIPT,
            receipt_text="历史回条 #R-011 显示 -0.0 ℃",
            device_id="DEV-HIST-4",
            note="回条显示负零",
        ),
    ]


_DUPLICATE_POOL: tuple[tuple[OriginalKind, str], ...] = (
    (OriginalKind.BSON_INT32, "42"),
    (OriginalKind.BSON_INT64, "42"),
    (OriginalKind.BSON_DECIMAL128, "42"),
    (OriginalKind.BSON_DOUBLE, "42.0"),
    (OriginalKind.BSON_INT32, "99"),
    (OriginalKind.BSON_INT32, "100"),
    (OriginalKind.BSON_DECIMAL128, "99.5"),
    (OriginalKind.BSON_DOUBLE, "99.5"),
    (OriginalKind.BSON_DECIMAL128, "100"),
    (OriginalKind.BSON_DOUBLE, "100.0"),
    (OriginalKind.BSON_DECIMAL128, "99.99999999999999"),
    (OriginalKind.BSON_DOUBLE, "99.99999999999999"),
)

_RECEIPT_TEMPLATES = (
    "设备回条 {ref} 2026-11-{day:02d} 读数={value} ℃",
    "纸质回条 {ref}：测量值 {value}（字迹清晰，未归档原始数据）",
    "终端显示回条 {ref} value={value} status=ok",
)
_RECEIPT_VALUES = ("97.3", "98.60", "99.5", "100", "42", "12.3456789", "-0.0", "88.8")


def _decimal_literal(rng: random.Random) -> str:
    whole_digits = rng.randint(1, 12)
    whole = rng.randint(0, 10**whole_digits - 1)
    frac_digits = rng.randint(0, 20)
    if frac_digits == 0:
        return str(whole)
    frac = rng.randint(0, 10**frac_digits - 1)
    return f"{whole}.{frac:0{frac_digits}d}"


def iter_generated_specs(count: int, seed: int) -> Iterator[SourceSpec]:
    """Yield ``count`` seeded mixed occurrences (excluding curated specials)."""
    rng = random.Random(seed)

    n_duplicate = min(6000, count)
    n_null = min(600, count - n_duplicate)
    n_missing = min(600, count - n_duplicate - n_null)
    n_receipt = min(12, count - n_duplicate - n_null - n_missing)
    numeric_total = count - n_duplicate - n_null - n_missing - n_receipt

    n_int32 = round(numeric_total * 0.25)
    n_int64 = round(numeric_total * 0.25)
    n_decimal = round(numeric_total * 0.22)
    n_double = numeric_total - n_int32 - n_int64 - n_decimal

    counters = {"i32": 0, "i64": 0, "dec": 0, "dbl": 0, "dup": 0, "null": 0, "miss": 0, "rcpt": 0}

    for _ in range(n_int32):
        counters["i32"] += 1
        int32_value = rng.randint(-2_147_483_648, 2_147_483_647)
        yield spec(
            f"GEN-I32-{counters['i32']:06d}",
            OriginalKind.BSON_INT32,
            str(int32_value),
            device_id=f"DEV-GI32-{counters['i32'] % 400}",
        )

    for _ in range(n_int64):
        counters["i64"] += 1
        int64_value = rng.randint(-9_223_372_036_854_775_808, 9_223_372_036_854_775_807)
        yield spec(
            f"GEN-I64-{counters['i64']:06d}",
            OriginalKind.BSON_INT64,
            str(int64_value),
            device_id=f"DEV-G64-{counters['i64'] % 400}",
        )

    for _ in range(n_decimal):
        counters["dec"] += 1
        token = _decimal_literal(rng)
        yield spec(
            f"GEN-DEC-{counters['dec']:06d}",
            OriginalKind.BSON_DECIMAL128,
            token,
            device_id=f"DEV-GDEC-{counters['dec'] % 400}",
        )

    for _ in range(n_double):
        counters["dbl"] += 1
        double_value = rng.uniform(-200.0, 200.0)
        if counters["dbl"] % 997 == 0:
            double_value = rng.uniform(99.0, 101.0)
        yield spec(
            f"GEN-DBL-{counters['dbl']:06d}",
            OriginalKind.BSON_DOUBLE,
            repr(double_value),
            device_id=f"DEV-GDBL-{counters['dbl'] % 400}",
        )

    for _ in range(n_duplicate):
        counters["dup"] += 1
        kind, token = _DUPLICATE_POOL[rng.randrange(len(_DUPLICATE_POOL))]
        yield spec(
            f"GEN-DUP-{counters['dup']:06d}",
            kind,
            token,
            device_id=f"DEV-DUP-{counters['dup'] % 120}",
            note="重复显示值池：同值不同发生，逐条记录",
        )

    for _ in range(n_null):
        counters["null"] += 1
        yield spec(
            f"GEN-NULL-{counters['null']:06d}",
            OriginalKind.BSON_NULL,
            device_id=f"DEV-NULL-{counters['null'] % 50}",
        )

    for _ in range(n_missing):
        counters["miss"] += 1
        yield spec(
            f"GEN-MISS-{counters['miss']:06d}",
            OriginalKind.NOT_REPORTED,
            device_id=f"DEV-MISS-{counters['miss'] % 50}",
        )

    for _ in range(n_receipt):
        counters["rcpt"] += 1
        ref = f"R-GEN-{counters['rcpt']:04d}"
        template = _RECEIPT_TEMPLATES[rng.randrange(len(_RECEIPT_TEMPLATES))]
        receipt_value = _RECEIPT_VALUES[rng.randrange(len(_RECEIPT_VALUES))]
        receipt = template.format(ref=ref, day=rng.randint(1, 28), value=receipt_value)
        yield spec(
            f"GEN-RCPT-{counters['rcpt']:06d}",
            OriginalKind.DISPLAY_RECEIPT,
            receipt_text=receipt,
            device_id=f"DEV-HIST-G{counters['rcpt'] % 20}",
        )


def generate_specs(
    total: int = DEFAULT_TOTAL, seed: int = DEFAULT_SEED, *, include_curated: bool = True
) -> list[SourceSpec]:
    """Return the full reproducible occurrence list (curated first)."""
    specs: list[SourceSpec] = []
    if include_curated:
        specs.extend(curated_specs())
    remaining = max(0, total - len(specs))
    specs.extend(iter_generated_specs(remaining, seed))
    if len(specs) != total:
        raise RuntimeError(f"corpus size mismatch: {len(specs)} != {total}")
    ids = [item.occurrence_id for item in specs]
    if len(set(ids)) != len(ids):
        raise RuntimeError("duplicate occurrence ids in generated corpus")
    return specs


def encode_value(kind: OriginalKind, token: str | None) -> Any:
    if kind is OriginalKind.BSON_INT32:
        return int(token or "0")
    if kind is OriginalKind.BSON_INT64:
        return Int64(int(token or "0"))
    if kind is OriginalKind.BSON_DOUBLE:
        return float(token or "0.0")
    if kind is OriginalKind.BSON_DECIMAL128:
        return Decimal128(token or "0")
    raise ValueError(f"cannot encode numeric value for kind {kind}")


def source_document(item: SourceSpec) -> dict[str, Any]:
    """Build the original BSON archive document for one occurrence."""
    doc: dict[str, Any] = {
        "_id": item.occurrence_id,
        "device_id": item.device_id,
        "field": item.field,
    }
    if item.kind in (
        OriginalKind.BSON_INT32,
        OriginalKind.BSON_INT64,
        OriginalKind.BSON_DOUBLE,
        OriginalKind.BSON_DECIMAL128,
    ):
        doc["reading"] = encode_value(item.kind, item.token)
    elif item.kind is OriginalKind.BSON_NULL:
        doc["reading"] = None
    elif item.kind is OriginalKind.NOT_REPORTED:
        # Deliberately omit ``reading``: the device never reported a value.
        pass
    elif item.kind is OriginalKind.DISPLAY_RECEIPT:
        # The receipt text is kept as the last field so artifact fragment
        # extraction can slice the measured expression from the JSON line.
        doc[EVIDENCE_MARKER] = RECEIPT_EVIDENCE
        doc[RECEIPT_FIELD] = item.receipt_text or ""
    else:  # pragma: no cover - exhaustive enum
        raise ValueError(f"unknown kind {item.kind}")
    return doc


def encode_source(item: SourceSpec) -> bytes:
    return bson.encode(source_document(item))


def partition_counts(total: int, volumes: int) -> list[int]:
    """Balanced contiguous partition sizes for ``total`` rows into volumes."""
    if volumes <= 0:
        raise ValueError("volumes must be positive")
    base, extra = divmod(total, volumes)
    return [base + (1 if index < extra else 0) for index in range(volumes)]


def write_corpus_dir(
    items: Sequence[SourceSpec] | Iterable[SourceSpec],
    workdir: str | Path,
    *,
    volumes: int = 8,
    shuffle_seed: int | None = None,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Write BSON volume files plus a manifest; return the manifest dict."""
    items_list = list(items)
    if shuffle_seed is not None:
        rng = random.Random(shuffle_seed)
        rng.shuffle(items_list)

    workdir = Path(workdir)
    volumes_dir = workdir / "volumes"
    volumes_dir.mkdir(parents=True, exist_ok=True)
    for old in volumes_dir.glob("volume-*.bson"):
        old.unlink()

    counts = partition_counts(len(items_list), volumes)
    manifest_volumes: list[dict[str, Any]] = []
    offset = 0
    for volume_index, count in enumerate(counts):
        chunk = items_list[offset : offset + count]
        offset += count
        name = f"volume-{volume_index:03d}.bson"
        raw_docs = (encode_source(item) for item in chunk)
        written = write_bson_volume(volumes_dir / name, raw_docs)
        if written != count:
            raise RuntimeError(f"volume {name} wrote {written} docs, expected {count}")
        manifest_volumes.append({"name": name, "count": count})

    manifest: dict[str, Any] = {
        "format": "measurement-handoff-bson-volumes/v1",
        "total": len(items_list),
        "seed": seed,
        "shuffle_seed": shuffle_seed,
        "volumes": manifest_volumes,
        "measurement_field": MEASUREMENT_FIELD,
        "receipt_field": RECEIPT_FIELD,
    }
    (workdir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return manifest


def discover_volume_paths(corpus_dir: str | Path) -> list[Path]:
    volumes_dir = Path(corpus_dir) / "volumes"
    return sorted(volumes_dir.glob("volume-*.bson"))
