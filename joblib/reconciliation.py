"""Weighted reconciliation of Joblib device fragments.

The shift board used to average the raw fragments produced by Joblib's
parallel workers as if every device and every observation had the same
weight.  That is wrong on three independent axes:

* devices report with very different observation weights, so fragments must
  be pooled with the *actual per-observation weights* rather than averaged
  fragment by fragment;
* the two metrics do not share missing positions inside a fragment, so each
  metric is summarized over its own valid observations while the covariance
  is computed on the pairwise co-observed rows;
* values can sit around ``1e12`` while the real movement is a few units, so
  naive summation and two-pass float cancellation make the fluctuation and
  even the correlation sign depend on fragment completion order.

This module provides the deterministic reconciliation engine used to fix
that schedule.  All moments are accumulated with :class:`decimal.Decimal`
at 60 digits of precision from the exact decimal representation of the
inputs; fragment summaries are mergeable and are combined in canonical
fragment-id order, so the result is independent of arrival, completion and
slice order.

Statistics (population conventions, weighted by the actual observation
weights ``w_i``)::

    W   = sum(w_i) over the relevant valid set
    mu  = sum(w_i * v_i) / W
    var = sum(w_i * (v_i - mu)^2) / W
    cov = sum_C(w_i * (x_i - mu_xC) * (y_i - mu_yC)) / W_C

where the marginal mean/variance of each metric use the rows where that
metric is observed, while the covariance (and the optional correlation) use
the pairwise co-observed set ``C`` and means recomputed on that set.

Reconciliation output is rounded to three decimal places in the original
units with banker's rounding (``ROUND_HALF_EVEN``); the signed covariance is
never clamped, so a negative sign survives.

The stateful part is :class:`ShiftReconciliationBoard`: an already confirmed
version stays queryable forever, and an approved correction is a pair of
incoming legs (a retraction of one high-weight segment and an addition of a
new segment) that may arrive in either order.  A new version is released
only when both legs have arrived *and* both approval vouchers are granted;
releasing is idempotent.

The long-scroll counterpart is :class:`ScrollArchive`, a disk-backed,
streaming, append-only archive of sealed segments.  Statistics over an
already sealed range are rebuilt from compact segment summaries (O(segments)
resident state, no raw old text), so growing the closed sample set to
100_000 records grows the archive files but not the resident old body.

The module is stdlib-only; the optional Joblib parallel path in
:func:`reconcile_fragments` uses ``joblib.Parallel`` when ``n_jobs != 1``.

题面要求 -> 实现入口（GSB1109-PERSONAL-62989）:

* 不得把 Joblib 设备片段直接等权平均 -> :func:`reconcile_fragments`
  按每条观测的实际权重合并可加矩摘要；:func:`average_fragment_means_naive`
  保留旧的错误算法仅作对照。
* 设备权重差异大、两指标缺值位置不同 -> :class:`NormalizedRow` 逐指标判缺
  （``None``/NaN）；边际均值/方差各用各指标的有效行，协方差只用共观测行。
* 值约一万亿而真实变化只有几点、波动与相关方向随完成顺序改变 ->
  Decimal 60 位精度累加 + 片段按稳定 ``fragment_id`` 规范序合并，
  置换完成顺序摘要与摘要指纹不变；协方差不做截断，符号保留。
* 需要有效观测数、总权重、加权总体均值/方差、共观测总体协方差 ->
  :class:`MetricSummary` / :class:`CoObservationSummary` 与
  :meth:`ReconciliationReport.to_reconciled_dict`。
* 三位小数、银行家舍入、协方差符号正确 -> :func:`round_banker_3`
  （``ROUND_HALF_EVEN``），对账视图输出固定三位小数字符串。
* 更正同时撤高权重旧段并补新段、两条来件可倒序 ->
  :meth:`ShiftReconciliationBoard.receive_retraction` /
  :meth:`receive_addition` 暂存于同一更正单。
* 两张批准单都获准才发行、旧确认版可查 ->
  :meth:`grant_approval` / :meth:`grant_both_approvals` 双闸；
  :meth:`release_correction` 不满足时抛 :class:`ReleaseBlockedError`，
  满足后生成不可变 :class:`VersionRecord`，``get_version`` 永久可查。
* 长卷可查已封范围、十万已结样本只增归档量不增驻留旧正文 ->
  :class:`ScrollArchive` 磁盘 JSONL 流式写入 + 紧凑段清单，
  :meth:`ScrollArchive.stats` 只合并段摘要，支持 ``up_to_seq`` 密封范围与
  游标分页、重开与摘要校验。
* 不同切片与完成顺序保持同一版可核结果 ->
  :meth:`ShiftReconciliationBoard.slice_version` / ``slice_current``
  按版本留存的逐片段摘要重算，报告带 ``input_digest`` / ``moments_digest``。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, getcontext
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

getcontext().prec = 60

ZERO = Decimal("0")
ONE = Decimal("1")
THREE_PLACES = Decimal("0.001")
SCHEMA_VERSION = "gsb1109.reconciliation/v1"

_FIRST_ALIASES = (
    "x",
    "metric_x",
    "metricx",
    "mx",
    "a",
    "m1",
    "metric1",
    "value_x",
    "value1",
    "指标x",
    "指标a",
    "指标A",
    "指标一",
    "指标1",
    "第一项指标",
)
_SECOND_ALIASES = (
    "y",
    "metric_y",
    "metricy",
    "my",
    "b",
    "m2",
    "metric2",
    "value_y",
    "value2",
    "指标y",
    "指标b",
    "指标B",
    "指标二",
    "指标2",
    "第二项指标",
)
_WEIGHT_ALIASES = (
    "weight",
    "weights",
    "w",
    "weight_value",
    "observation_weight",
    "obs_weight",
    "观测权重",
    "权重",
    "权",
)
_ID_ALIASES = ("fragment_id", "segment_id", "id", "key", "name")
_DEVICE_ALIASES = ("device", "device_id", "source", "device_name", "worker", "设备")
_ROWS_ALIASES = (
    "rows",
    "observations",
    "samples",
    "records",
    "items",
    "data",
    "points",
)
_RETRACTION_LEG = "retraction"
_ADDITION_LEG = "addition"
_LEGS = (_RETRACTION_LEG, _ADDITION_LEG)


# ---------------------------------------------------------------------------
# Decimal / rounding helpers
# ---------------------------------------------------------------------------


def canonical_decimal(value: Decimal | None) -> str | None:
    """Fixed-point canonical text for a Decimal (stable inside digests)."""
    if value is None:
        return None
    return format(value, "f")


def to_decimal(value: Any) -> Decimal:
    """Convert a numeric input to an exact Decimal.

    Floats are converted through their shortest round-trip representation
    (``repr``), so a JSON-literal ``1.2335`` stays the decimal ``1.2335``
    instead of the binary approximation.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if math.isnan(value):
            raise ValueError("NaN is not a valid observation value")
        if math.isinf(value):
            raise ValueError("infinite value is not a valid observation value")
        return Decimal(repr(value))
    text = str(value).strip()
    if not text:
        raise ValueError("empty numeric value")
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"cannot interpret {value!r} as a number") from exc


def is_missing(value: Any) -> bool:
    """Return True for ``None`` and NaN-like missing markers."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, Decimal):
        return not value.is_finite() and value.is_nan()
    text = str(value).strip().lower()
    return text in ("", "nan", "NaN", "none", "null", "nat", "pd.na", "nan")


def round_banker_3(value: Any) -> Decimal | None:
    """Round to exactly three decimal places using banker's rounding.

    Returns a :class:`Decimal` quantized to ``0.001`` with
    :data:`decimal.ROUND_HALF_EVEN`.  ``None`` maps to ``None``.
    """
    if value is None:
        return None
    if isinstance(value, Decimal) and value.is_nan():
        return None
    decimal_value = value if isinstance(value, Decimal) else to_decimal(value)
    return decimal_value.quantize(THREE_PLACES, rounding=ROUND_HALF_EVEN)


def format_reconciled_3(value: Any) -> str | None:
    """Format a value as a fixed three-decimal string (banker's rounding)."""
    rounded = round_banker_3(value)
    if rounded is None:
        return None
    return format(rounded, "f")


def canonical_json(payload: Any) -> str:
    """Deterministic JSON text used for content digests."""

    def default(obj: Any) -> Any:
        if isinstance(obj, Decimal):
            return format(obj, "f")
        if isinstance(obj, Path):
            return str(obj)
        if isinstance(obj, (set, frozenset)):
            return sorted(obj, key=repr)
        return str(obj)

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=default,
    )


def sha256_hex(text: str | bytes) -> str:
    if isinstance(text, str):
        text = text.encode("utf-8")
    return hashlib.sha256(text).hexdigest()


# ---------------------------------------------------------------------------
# Input records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Observation:
    """One observation row with the two metrics and its observation weight."""

    first: Any = None
    second: Any = None
    weight: Any = ONE
    row_id: str | None = None

    @property
    def x(self) -> Any:
        """Alias for the first metric (``x``)."""
        return self.first

    @property
    def y(self) -> Any:
        """Alias for the second metric (``y``)."""
        return self.second


@dataclass(frozen=True)
class NormalizedRow:
    """A row after exact decimal normalization (metric values may be missing)."""

    first: Decimal | None
    second: Decimal | None
    weight: Decimal
    row_id: str | None = None


@dataclass(frozen=True)
class Fragment:
    """A device fragment (one Joblib task chunk) carrying observation rows."""

    fragment_id: str
    rows: Sequence[Any]
    device: str | None = None

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "Fragment":
        if not isinstance(mapping, Mapping):
            raise TypeError(f"fragment must be a mapping, got {type(mapping)!r}")
        fragment_id = _pick_alias(mapping, _ID_ALIASES)
        if fragment_id is None:
            raise ValueError("fragment mapping needs an id/fragment_id/segment_id key")
        rows = _pick_alias(mapping, _ROWS_ALIASES)
        if rows is None:
            raise ValueError(f"fragment {fragment_id!r} has no rows/observations key")
        device = _pick_alias(mapping, _DEVICE_ALIASES)
        return cls(
            fragment_id=str(fragment_id),
            rows=list(rows),
            device=None if device is None else str(device),
        )


@dataclass(frozen=True)
class NormalizedFragment:
    fragment_id: str
    rows: tuple[NormalizedRow, ...]
    device: str | None = None


def _lowered_keys(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key).strip().lower(): value for key, value in mapping.items()}


def _pick_alias(mapping: Mapping[str, Any], aliases: Sequence[str]) -> Any:
    lowered = _lowered_keys(mapping)
    for alias in aliases:
        key = alias.strip().lower()
        if key in lowered and lowered[key] is not None:
            return lowered[key]
    return None


def _coerce_metric(value: Any) -> Decimal | None:
    if is_missing(value):
        return None
    return to_decimal(value)


def normalize_row(row: Any, metric_names: Sequence[str] = ("x", "y")) -> NormalizedRow:
    """Normalize one row from an Observation, mapping, tuple or list."""
    if isinstance(row, Observation):
        first_raw, second_raw, weight_raw = row.first, row.second, row.weight
        row_id = row.row_id
    elif isinstance(row, Mapping):
        first_raw = _pick_alias(row, _FIRST_ALIASES)
        second_raw = _pick_alias(row, _SECOND_ALIASES)
        weight_raw = _pick_alias(row, _WEIGHT_ALIASES)
        if weight_raw is None:
            weight_raw = ONE
        row_id = _pick_alias(row, ("row_id", "id", "记录id"))
        if row_id is not None:
            row_id = str(row_id)
        # Allow metric names to be used directly as mapping keys.
        if first_raw is None and metric_names[0] in row:
            first_raw = row[metric_names[0]]
        if second_raw is None and metric_names[1] in row:
            second_raw = row[metric_names[1]]
    elif isinstance(row, (tuple, list)):
        if len(row) == 2:
            first_raw, second_raw = row
            weight_raw = ONE
        elif len(row) >= 3:
            first_raw, second_raw, weight_raw = row[0], row[1], row[2]
        else:
            raise ValueError(f"row tuple must have 2 or 3 entries, got {len(row)}")
        row_id = None
    else:
        raise TypeError(f"unsupported observation row type: {type(row)!r}")

    first = _coerce_metric(first_raw)
    second = _coerce_metric(second_raw)
    weight = to_decimal(weight_raw)
    if weight < ZERO:
        raise ValueError("observation weights must be non-negative")
    return NormalizedRow(first=first, second=second, weight=weight, row_id=row_id)


def normalize_fragment(
    fragment: Any, metric_names: Sequence[str] = ("x", "y")
) -> NormalizedFragment:
    """Normalize a :class:`Fragment`, mapping or ``(id, rows)`` pair."""
    if isinstance(fragment, NormalizedFragment):
        return fragment
    if isinstance(fragment, Fragment):
        fragment_id = fragment.fragment_id
        rows = fragment.rows
        device = fragment.device
    elif isinstance(fragment, Mapping):
        parsed = Fragment.from_mapping(fragment)
        fragment_id, rows, device = parsed.fragment_id, parsed.rows, parsed.device
    elif isinstance(fragment, tuple) and len(fragment) == 2:
        fragment_id, rows = fragment
        device = None
    else:
        raise TypeError(f"unsupported fragment type: {type(fragment)!r}")
    normalized_rows = tuple(normalize_row(row, metric_names) for row in rows)
    return NormalizedFragment(
        fragment_id=str(fragment_id), rows=normalized_rows, device=device
    )


# ---------------------------------------------------------------------------
# Mergeable weighted moments
# ---------------------------------------------------------------------------


@dataclass
class MomentSummary:
    """All additive moments for one row set.

    The marginal sums track each metric over its own valid rows; the ``co_*``
    sums track the pairwise co-observed rows.  Every field is additive, so
    summaries of fragments can be merged in any canonical order.
    """

    count_first: int = 0
    count_second: int = 0
    count_co: int = 0
    weight_first: Decimal = field(default_factory=lambda: ZERO)
    sum_first: Decimal = field(default_factory=lambda: ZERO)
    sum_first_sq: Decimal = field(default_factory=lambda: ZERO)
    weight_second: Decimal = field(default_factory=lambda: ZERO)
    sum_second: Decimal = field(default_factory=lambda: ZERO)
    sum_second_sq: Decimal = field(default_factory=lambda: ZERO)
    co_weight: Decimal = field(default_factory=lambda: ZERO)
    co_sum_first: Decimal = field(default_factory=lambda: ZERO)
    co_sum_second: Decimal = field(default_factory=lambda: ZERO)
    co_sum_first_sq: Decimal = field(default_factory=lambda: ZERO)
    co_sum_second_sq: Decimal = field(default_factory=lambda: ZERO)
    co_sum_product: Decimal = field(default_factory=lambda: ZERO)

    def add_row(self, row: NormalizedRow) -> None:
        weight = row.weight
        if row.first is not None:
            value = row.first
            self.count_first += 1
            self.weight_first += weight
            self.sum_first += weight * value
            self.sum_first_sq += weight * value * value
        if row.second is not None:
            value = row.second
            self.count_second += 1
            self.weight_second += weight
            self.sum_second += weight * value
            self.sum_second_sq += weight * value * value
        if row.first is not None and row.second is not None:
            first, second = row.first, row.second
            self.count_co += 1
            self.co_weight += weight
            self.co_sum_first += weight * first
            self.co_sum_second += weight * second
            self.co_sum_first_sq += weight * first * first
            self.co_sum_second_sq += weight * second * second
            self.co_sum_product += weight * first * second

    def merge(self, other: "MomentSummary") -> "MomentSummary":
        self.count_first += other.count_first
        self.count_second += other.count_second
        self.count_co += other.count_co
        self.weight_first += other.weight_first
        self.sum_first += other.sum_first
        self.sum_first_sq += other.sum_first_sq
        self.weight_second += other.weight_second
        self.sum_second += other.sum_second
        self.sum_second_sq += other.sum_second_sq
        self.co_weight += other.co_weight
        self.co_sum_first += other.co_sum_first
        self.co_sum_second += other.co_sum_second
        self.co_sum_first_sq += other.co_sum_first_sq
        self.co_sum_second_sq += other.co_sum_second_sq
        self.co_sum_product += other.co_sum_product
        return self

    def add_fragment(self, fragment: NormalizedFragment) -> None:
        for row in fragment.rows:
            self.add_row(row)

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "count_first": self.count_first,
            "count_second": self.count_second,
            "count_co": self.count_co,
            "weight_first": canonical_decimal(self.weight_first),
            "sum_first": canonical_decimal(self.sum_first),
            "sum_first_sq": canonical_decimal(self.sum_first_sq),
            "weight_second": canonical_decimal(self.weight_second),
            "sum_second": canonical_decimal(self.sum_second),
            "sum_second_sq": canonical_decimal(self.sum_second_sq),
            "co_weight": canonical_decimal(self.co_weight),
            "co_sum_first": canonical_decimal(self.co_sum_first),
            "co_sum_second": canonical_decimal(self.co_sum_second),
            "co_sum_first_sq": canonical_decimal(self.co_sum_first_sq),
            "co_sum_second_sq": canonical_decimal(self.co_sum_second_sq),
            "co_sum_product": canonical_decimal(self.co_sum_product),
        }

    @classmethod
    def from_canonical_dict(cls, data: Mapping[str, Any]) -> "MomentSummary":
        summary = cls()
        summary.count_first = int(data["count_first"])
        summary.count_second = int(data["count_second"])
        summary.count_co = int(data["count_co"])
        for name in (
            "weight_first",
            "sum_first",
            "sum_first_sq",
            "weight_second",
            "sum_second",
            "sum_second_sq",
            "co_weight",
            "co_sum_first",
            "co_sum_second",
            "co_sum_first_sq",
            "co_sum_second_sq",
            "co_sum_product",
        ):
            setattr(summary, name, Decimal(data[name]))
        return summary


def summarize_rows(
    rows: Iterable[Any], metric_names: Sequence[str] = ("x", "y")
) -> MomentSummary:
    summary = MomentSummary()
    for row in rows:
        summary.add_row(normalize_row(row, metric_names))
    return summary


def summarize_fragment(
    fragment: Any, metric_names: Sequence[str] = ("x", "y")
) -> tuple[str, MomentSummary]:
    """Return ``(fragment_id, summary)``; top-level for Joblib pickling."""
    normalized = normalize_fragment(fragment, metric_names)
    summary = MomentSummary()
    summary.add_fragment(normalized)
    return normalized.fragment_id, summary


# ---------------------------------------------------------------------------
# Report data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricSummary:
    """Weighted population moments for one metric over its valid rows."""

    name: str
    effective_observations: int
    total_weight: float
    mean: float
    population_variance: float
    population_stddev: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "effective_observations": self.effective_observations,
            "total_weight": self.total_weight,
            "mean": self.mean,
            "population_variance": self.population_variance,
            "population_stddev": self.population_stddev,
        }


@dataclass(frozen=True)
class CoObservationSummary:
    """Weighted population covariance on pairwise co-observed rows."""

    effective_observations: int
    total_weight: float
    mean_first: float
    mean_second: float
    variance_first: float
    variance_second: float
    population_covariance: float
    population_correlation: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_observations": self.effective_observations,
            "total_weight": self.total_weight,
            "mean_first": self.mean_first,
            "mean_second": self.mean_second,
            "variance_first": self.variance_first,
            "variance_second": self.variance_second,
            "population_covariance": self.population_covariance,
            "population_correlation": self.population_correlation,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    """The verifiable reconciliation result for one version/slice scope."""

    metric_names: tuple[str, str]
    metrics: Mapping[str, MetricSummary]
    coobservation: CoObservationSummary
    fragment_ids: tuple[str, ...]
    input_digest: str
    moments_digest: str
    version_id: str | None = None
    slice_info: Mapping[str, Any] | None = None
    schema_version: str = SCHEMA_VERSION
    reconciled: Mapping[str, Any] = field(default_factory=dict)

    def metric(self, name: str) -> MetricSummary:
        return self.metrics[name]

    @property
    def first_metric(self) -> MetricSummary:
        return self.metrics[self.metric_names[0]]

    @property
    def second_metric(self) -> MetricSummary:
        return self.metrics[self.metric_names[1]]

    def to_reconciled_dict(self) -> dict[str, Any]:
        """JSON-safe ledger view; every statistic is a 3-decimal string."""
        return dict(self.reconciled)

    def to_raw_dict(self) -> dict[str, Any]:
        """Programmatic view with full float precision."""
        return {
            "schema_version": self.schema_version,
            "version_id": self.version_id,
            "metric_names": list(self.metric_names),
            "fragment_ids": list(self.fragment_ids),
            "slice_info": dict(self.slice_info) if self.slice_info else None,
            "input_digest": self.input_digest,
            "moments_digest": self.moments_digest,
            "metrics": {
                name: metric.to_dict() for name, metric in self.metrics.items()
            },
            "coobservation": self.coobservation.to_dict(),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_reconciled_dict(), indent=indent, ensure_ascii=False)


def _weighted_metric(
    summary: MomentSummary, which: str, name: str
) -> tuple[MetricSummary, dict[str, str]]:
    if which == "first":
        count = summary.count_first
        weight_total = summary.weight_first
        sum_value = summary.sum_first
        sum_sq = summary.sum_first_sq
    else:
        count = summary.count_second
        weight_total = summary.weight_second
        sum_value = summary.sum_second
        sum_sq = summary.sum_second_sq

    if count == 0 or weight_total == ZERO:
        metric = MetricSummary(
            name=name,
            effective_observations=count,
            total_weight=float(weight_total),
            mean=float("nan"),
            population_variance=float("nan"),
            population_stddev=None,
        )
        rounded = {
            "effective_observations": count,
            "total_weight": format_reconciled_3(weight_total),
            "mean": None,
            "population_variance": None,
            "population_stddev": None,
        }
        return metric, rounded

    mean_dec = sum_value / weight_total
    variance_dec = sum_sq / weight_total - mean_dec * mean_dec
    if variance_dec < ZERO:
        # Non-negative by construction; only decimal rounding noise can make
        # a constant series look infinitesimally negative.
        variance_dec = ZERO
    stddev_dec = variance_dec.sqrt()

    metric = MetricSummary(
        name=name,
        effective_observations=count,
        total_weight=float(weight_total),
        mean=float(mean_dec),
        population_variance=float(variance_dec),
        population_stddev=float(stddev_dec),
    )
    rounded = {
        "effective_observations": count,
        "total_weight": format_reconciled_3(weight_total),
        "mean": format_reconciled_3(mean_dec),
        "population_variance": format_reconciled_3(variance_dec),
        "population_stddev": format_reconciled_3(stddev_dec),
    }
    return metric, rounded


def build_report(
    summary: MomentSummary,
    metric_names: Sequence[str],
    *,
    version_id: str | None = None,
    fragment_ids: Sequence[str] = (),
    slice_info: Mapping[str, Any] | None = None,
    input_digest: str | None = None,
    input_payload: Any = None,
) -> ReconciliationReport:
    """Derive a :class:`ReconciliationReport` from a merged summary."""
    first_name, second_name = metric_names[0], metric_names[1]
    first_metric, first_rounded = _weighted_metric(summary, "first", first_name)
    second_metric, second_rounded = _weighted_metric(summary, "second", second_name)

    if summary.count_co == 0 or summary.co_weight == ZERO:
        co = CoObservationSummary(
            effective_observations=0,
            total_weight=float(summary.co_weight),
            mean_first=float("nan"),
            mean_second=float("nan"),
            variance_first=float("nan"),
            variance_second=float("nan"),
            population_covariance=float("nan"),
            population_correlation=None,
        )
        co_rounded: dict[str, Any] = {
            "effective_observations": 0,
            "total_weight": format_reconciled_3(summary.co_weight),
            "mean_first": None,
            "mean_second": None,
            "variance_first": None,
            "variance_second": None,
            "population_covariance": None,
            "population_correlation": None,
        }
    else:
        weight_c = summary.co_weight
        mean_first_c = summary.co_sum_first / weight_c
        mean_second_c = summary.co_sum_second / weight_c
        var_first_c = summary.co_sum_first_sq / weight_c - mean_first_c * mean_first_c
        var_second_c = (
            summary.co_sum_second_sq / weight_c - mean_second_c * mean_second_c
        )
        if var_first_c < ZERO:
            var_first_c = ZERO
        if var_second_c < ZERO:
            var_second_c = ZERO
        covariance_c = summary.co_sum_product / weight_c - mean_first_c * mean_second_c
        denom = (var_first_c * var_second_c).sqrt()
        correlation_c = covariance_c / denom if denom > ZERO else None

        co = CoObservationSummary(
            effective_observations=summary.count_co,
            total_weight=float(weight_c),
            mean_first=float(mean_first_c),
            mean_second=float(mean_second_c),
            variance_first=float(var_first_c),
            variance_second=float(var_second_c),
            population_covariance=float(covariance_c),
            population_correlation=None
            if correlation_c is None
            else float(correlation_c),
        )
        co_rounded = {
            "effective_observations": summary.count_co,
            "total_weight": format_reconciled_3(weight_c),
            "mean_first": format_reconciled_3(mean_first_c),
            "mean_second": format_reconciled_3(mean_second_c),
            "variance_first": format_reconciled_3(var_first_c),
            "variance_second": format_reconciled_3(var_second_c),
            "population_covariance": format_reconciled_3(covariance_c),
            "population_correlation": (
                None if correlation_c is None else format_reconciled_3(correlation_c)
            ),
        }

    if input_digest is None:
        input_digest = sha256_hex(
            canonical_json(
                input_payload if input_payload is not None else summary.canonical_dict()
            )
        )
    moments_digest = sha256_hex(canonical_json(summary.canonical_dict()))

    reconciled = {
        "schema_version": SCHEMA_VERSION,
        "version_id": version_id,
        "metric_names": [first_name, second_name],
        "fragment_ids": list(fragment_ids),
        "slice": dict(slice_info) if slice_info else None,
        "input_digest": input_digest,
        "moments_digest": moments_digest,
        "metrics": {first_name: first_rounded, second_name: second_rounded},
        "coobservation": co_rounded,
    }

    return ReconciliationReport(
        metric_names=(first_name, second_name),
        metrics={first_name: first_metric, second_name: second_metric},
        coobservation=co,
        fragment_ids=tuple(fragment_ids),
        input_digest=input_digest,
        moments_digest=moments_digest,
        version_id=version_id,
        slice_info=slice_info,
        reconciled=reconciled,
    )


def digest_normalized_fragments(
    fragments: Sequence[NormalizedFragment], metric_names: Sequence[str]
) -> str:
    payload = {
        "metric_names": list(metric_names),
        "fragments": [
            {
                "fragment_id": fragment.fragment_id,
                "device": fragment.device,
                "rows": [
                    [
                        canonical_decimal(row.first),
                        canonical_decimal(row.second),
                        canonical_decimal(row.weight),
                        row.row_id,
                    ]
                    for row in fragment.rows
                ],
            }
            for fragment in fragments
        ],
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# One-shot reconciliation facades
# ---------------------------------------------------------------------------


def reconcile_rows(
    rows: Iterable[Any],
    metric_names: Sequence[str] = ("x", "y"),
    *,
    version_id: str | None = None,
    slice_info: Mapping[str, Any] | None = None,
) -> ReconciliationReport:
    """Reconcile a flat iterable of observation rows."""
    normalized = [normalize_row(row, metric_names) for row in rows]
    summary = MomentSummary()
    for row in normalized:
        summary.add_row(row)
    payload = {
        "metric_names": list(metric_names),
        "rows": [
            [
                canonical_decimal(row.first),
                canonical_decimal(row.second),
                canonical_decimal(row.weight),
                row.row_id,
            ]
            for row in normalized
        ],
    }
    return build_report(
        summary,
        metric_names,
        version_id=version_id,
        slice_info=slice_info,
        input_digest=sha256_hex(canonical_json(payload)),
        input_payload=payload,
    )


def _merge_fragment_summaries(
    fragments: Sequence[NormalizedFragment],
    metric_names: Sequence[str],
    n_jobs: int = 1,
    backend: str | None = None,
) -> MomentSummary:
    ordered = sorted(fragments, key=lambda fragment: fragment.fragment_id)
    if n_jobs is not None and n_jobs != 1:
        from joblib import Parallel, delayed

        results = Parallel(n_jobs=n_jobs, backend=backend)(
            delayed(summarize_fragment)(fragment, metric_names) for fragment in ordered
        )
        summaries = dict(results)
    else:
        summaries = {
            fragment.fragment_id: summarize_fragment(fragment, metric_names)[1]
            for fragment in ordered
        }
    merged = MomentSummary()
    for fragment in ordered:
        merged.merge(summaries[fragment.fragment_id])
    return merged


def reconcile_fragments(
    fragments: Iterable[Any],
    metric_names: Sequence[str] = ("x", "y"),
    *,
    version_id: str | None = None,
    slice_info: Mapping[str, Any] | None = None,
    n_jobs: int = 1,
    backend: str | None = None,
) -> ReconciliationReport:
    """Reconcile device fragments with actual per-observation weights.

    Fragment summaries are combined in canonical fragment-id order; using
    ``n_jobs != 1`` runs the per-fragment summaries through Joblib's
    :class:`~joblib.Parallel` (completion order cannot change the result).
    """
    normalized = [normalize_fragment(fragment, metric_names) for fragment in fragments]
    # Canonical order makes the content digest independent of completion /
    # arrival order even when fragments are supplied in different permutations.
    normalized.sort(key=lambda fragment: fragment.fragment_id)
    digest = digest_normalized_fragments(normalized, metric_names)
    merged = _merge_fragment_summaries(
        normalized, metric_names, n_jobs=n_jobs, backend=backend
    )
    ordered_ids = tuple(fragment.fragment_id for fragment in normalized)
    return build_report(
        merged,
        metric_names,
        version_id=version_id,
        fragment_ids=ordered_ids,
        slice_info=slice_info,
        input_digest=digest,
    )


def average_fragment_means_naive(
    fragments: Iterable[Any], metric_names: Sequence[str] = ("x", "y")
) -> dict[str, float]:
    """The defective baseline schedule: unweighted average of fragment means.

    Kept as a contrast helper for tests/demos.  It ignores observation
    weights and per-metric missingness and is order-sensitive in floating
    point when fragments are folded sequentially.
    """
    result: dict[str, list[float]] = {name: [] for name in metric_names}
    for fragment in fragments:
        normalized = normalize_fragment(fragment, metric_names)
        summary = MomentSummary()
        summary.add_fragment(normalized)
        first, _ = _weighted_metric(summary, "first", metric_names[0])
        second, _ = _weighted_metric(summary, "second", metric_names[1])
        if math.isfinite(first.mean):
            result[metric_names[0]].append(first.mean)
        if math.isfinite(second.mean):
            result[metric_names[1]].append(second.mean)
    return {
        name: (sum(values) / len(values) if values else float("nan"))
        for name, values in result.items()
    }


# ---------------------------------------------------------------------------
# Small functional entry points for direct numeric use
# ---------------------------------------------------------------------------


def _weighted_one_metric(
    values: Sequence[Any], weights: Sequence[Any] | None
) -> ReconciliationReport:
    if weights is None:
        weights = [ONE] * len(values)
    if len(weights) != len(values):
        raise ValueError("values and weights must have the same length")
    rows = [
        {"x": value, "y": None, "weight": weight}
        for value, weight in zip(values, weights)
    ]
    return reconcile_rows(rows, metric_names=("x", "y"))


def weighted_mean(values: Sequence[Any], weights: Sequence[Any] | None = None) -> float:
    """Weighted population mean over non-missing ``values``."""
    report = _weighted_one_metric(values, weights)
    if report.first_metric.effective_observations == 0:
        raise ValueError("no non-missing values to average")
    return report.first_metric.mean


def weighted_population_variance(
    values: Sequence[Any], weights: Sequence[Any] | None = None
) -> float:
    """Weighted population variance (denominator is the total weight)."""
    report = _weighted_one_metric(values, weights)
    if report.first_metric.effective_observations == 0:
        raise ValueError("no non-missing values for variance")
    return report.first_metric.population_variance


def weighted_population_covariance(
    first_values: Sequence[Any],
    second_values: Sequence[Any],
    weights: Sequence[Any] | None = None,
) -> float:
    """Weighted population covariance on pairwise co-observed aligned rows.

    ``None``/NaN in either sequence removes that row from the co-observation
    set; the signed result is never clamped.
    """
    if len(first_values) != len(second_values):
        raise ValueError("first_values and second_values must have the same length")
    if weights is None:
        weights = [ONE] * len(first_values)
    if len(weights) != len(first_values):
        raise ValueError("weights must align with the value sequences")
    rows = [
        {"x": first, "y": second, "weight": weight}
        for first, second, weight in zip(first_values, second_values, weights)
    ]
    report = reconcile_rows(rows, metric_names=("x", "y"))
    if report.coobservation.effective_observations == 0:
        raise ValueError("no pairwise co-observed rows for covariance")
    return report.coobservation.population_covariance


def reconcile(
    data: Iterable[Any],
    metric_names: Sequence[str] = ("x", "y"),
    *,
    version_id: str | None = None,
    n_jobs: int = 1,
) -> ReconciliationReport:
    """Dispatcher: reconcile flat rows or a sequence of fragments.

    A mapping is treated as a fragment when it carries an id/segment key and
    a rows/observations key, or when it is a :class:`Fragment`; otherwise the
    items are interpreted as observation rows.
    """
    items = list(data)
    if items and any(
        isinstance(item, (Fragment, NormalizedFragment))
        or (
            isinstance(item, Mapping)
            and _pick_alias(item, _ID_ALIASES) is not None
            and _pick_alias(item, _ROWS_ALIASES) is not None
        )
        for item in items
    ):
        return reconcile_fragments(
            items, metric_names, version_id=version_id, n_jobs=n_jobs
        )
    return reconcile_rows(items, metric_names, version_id=version_id)


# ---------------------------------------------------------------------------
# Versioned, approval-gated correction board
# ---------------------------------------------------------------------------


class ReconciliationError(RuntimeError):
    """Base class for board/archive contract violations."""


class ReleaseBlockedError(ReconciliationError):
    """Raised when a correction cannot yet be published."""

    def __init__(
        self, correction_id: str, blockers: Sequence[str], status: Mapping[str, Any]
    ):
        self.correction_id = correction_id
        self.blockers = tuple(blockers)
        self.status = dict(status)
        details = ", ".join(self.blockers)
        super().__init__(f"correction {correction_id!r} is not releasable: {details}")


class UnknownSegmentError(ReconciliationError):
    """A retraction references a segment absent from the confirmed version."""


@dataclass(frozen=True)
class VersionRecord:
    """An immutable confirmed result version."""

    version_id: str
    parent_version_id: str | None
    sequence: int
    kind: str
    report: ReconciliationReport
    fragment_summaries: tuple[tuple[str, str | None, MomentSummary], ...]
    correction_id: str | None = None
    approvals: tuple[tuple[str, str | None], ...] = ()
    change: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "parent_version_id": self.parent_version_id,
            "sequence": self.sequence,
            "kind": self.kind,
            "correction_id": self.correction_id,
            "approvals": {leg: approver for leg, approver in self.approvals},
            "change": dict(self.change) if self.change else None,
            "report": self.report.to_reconciled_dict(),
        }


@dataclass
class _CorrectionState:
    correction_id: str
    retraction_segment_id: str | None = None
    retraction_event_id: str | None = None
    retraction_approved: bool = False
    retraction_approver: str | None = None
    addition_fragment: NormalizedFragment | None = None
    addition_event_id: str | None = None
    addition_approved: bool = False
    addition_approver: str | None = None
    released_version_id: str | None = None
    seen_event_ids: set[str] = field(default_factory=set)

    def leg_status(self, leg: str) -> dict[str, Any]:
        if leg == _RETRACTION_LEG:
            received = self.retraction_segment_id is not None
            return {
                "received": received,
                "segment_id": self.retraction_segment_id,
                "event_id": self.retraction_event_id,
                "approved": self.retraction_approved,
                "approver": self.retraction_approver,
            }
        received = self.addition_fragment is not None
        return {
            "received": received,
            "fragment_id": None
            if self.addition_fragment is None
            else self.addition_fragment.fragment_id,
            "event_id": self.addition_event_id,
            "approved": self.addition_approved,
            "approver": self.addition_approver,
        }

    def blockers(self) -> list[str]:
        blockers: list[str] = []
        if self.retraction_segment_id is None:
            blockers.append("retraction_leg_missing")
        elif not self.retraction_approved:
            blockers.append("retraction_approval_missing")
        if self.addition_fragment is None:
            blockers.append("addition_leg_missing")
        elif not self.addition_approved:
            blockers.append("addition_approval_missing")
        return blockers

    def status(self) -> dict[str, Any]:
        blockers = self.blockers()
        return {
            "correction_id": self.correction_id,
            "legs": {
                _RETRACTION_LEG: self.leg_status(_RETRACTION_LEG),
                _ADDITION_LEG: self.leg_status(_ADDITION_LEG),
            },
            "ready": not blockers and self.released_version_id is None,
            "released_version_id": self.released_version_id,
            "blockers": blockers,
        }


class ShiftReconciliationBoard:
    """Versioned reconciliation board with dual-approval correction gates.

    The board keeps the fragment registry of the latest *confirmed* version
    plus staged correction state.  Confirmed :class:`VersionRecord` objects
    are append-only and remain queryable by id after newer versions ship.
    """

    def __init__(self, metric_names: Sequence[str] = ("x", "y")) -> None:
        self.metric_names = tuple(metric_names)
        self._fragments: dict[str, NormalizedFragment] = {}
        self._versions: list[VersionRecord] = []
        self._versions_by_id: dict[str, VersionRecord] = {}
        self._corrections: dict[str, _CorrectionState] = {}
        self._version_counter = 0

    # -- baseline / current registry ---------------------------------------

    def ingest_fragment(self, fragment: Any) -> str:
        """Add (or replace) a fragment in the current confirmed registry."""
        normalized = normalize_fragment(fragment, self.metric_names)
        self._fragments[normalized.fragment_id] = normalized
        return normalized.fragment_id

    def publish_baseline(
        self,
        fragments: Iterable[Any] | None = None,
        version_id: str | None = None,
    ) -> VersionRecord:
        """Confirm the initial baseline version from the current registry."""
        if fragments is not None:
            for fragment in fragments:
                self.ingest_fragment(fragment)
        if not self._fragments:
            raise ReconciliationError("cannot publish a baseline with no fragments")
        self._version_counter += 1
        vid = version_id or f"v{self._version_counter}"
        if vid in self._versions_by_id:
            raise ReconciliationError(f"version {vid!r} already exists")
        record = self._build_version_record(
            version_id=vid,
            parent=None,
            kind="baseline",
            correction_id=None,
            approvals=(),
            change=None,
        )
        self._append_version(record)
        return record

    def _build_version_record(
        self,
        *,
        version_id: str,
        parent: str | None,
        kind: str,
        correction_id: str | None,
        approvals: tuple[tuple[str, str | None], ...],
        change: Mapping[str, Any] | None,
        fragments: Mapping[str, NormalizedFragment] | None = None,
        slice_info: Mapping[str, Any] | None = None,
    ) -> VersionRecord:
        registry = self._fragments if fragments is None else fragments
        ordered = [registry[fragment_id] for fragment_id in sorted(registry)]
        digest = digest_normalized_fragments(ordered, self.metric_names)
        merged = MomentSummary()
        fragment_summaries: list[tuple[str, str | None, MomentSummary]] = []
        for fragment in ordered:
            summary = MomentSummary()
            summary.add_fragment(fragment)
            fragment_summaries.append((fragment.fragment_id, fragment.device, summary))
            merged.merge(summary)
        report = build_report(
            merged,
            self.metric_names,
            version_id=version_id,
            fragment_ids=tuple(fragment.fragment_id for fragment in ordered),
            slice_info=slice_info,
            input_digest=digest,
        )
        return VersionRecord(
            version_id=version_id,
            parent_version_id=parent,
            sequence=len(self._versions) + 1,
            kind=kind,
            report=report,
            fragment_summaries=tuple(fragment_summaries),
            correction_id=correction_id,
            approvals=approvals,
            change=dict(change) if change else None,
        )

    def _append_version(self, record: VersionRecord) -> None:
        self._versions.append(record)
        self._versions_by_id[record.version_id] = record

    # -- correction inbound legs (order independent) ----------------------

    def _correction(self, correction_id: str) -> _CorrectionState:
        if correction_id not in self._corrections:
            self._corrections[correction_id] = _CorrectionState(
                correction_id=correction_id
            )
        return self._corrections[correction_id]

    def _dedupe_event(self, state: _CorrectionState, event_id: str | None) -> bool:
        if event_id is None:
            return True
        if event_id in state.seen_event_ids:
            return False
        state.seen_event_ids.add(event_id)
        return True

    def receive_retraction(
        self,
        correction_id: str,
        segment_id: str,
        *,
        event_id: str | None = None,
        approved: bool = False,
        approver: str | None = None,
    ) -> dict[str, Any]:
        """Receive the withdrawal leg of a correction (any arrival order)."""
        state = self._correction(correction_id)
        if not self._dedupe_event(state, event_id):
            return state.status()
        state.retraction_segment_id = str(segment_id)
        state.retraction_event_id = event_id
        if approved:
            state.retraction_approved = True
            state.retraction_approver = approver
        return state.status()

    def receive_addition(
        self,
        correction_id: str,
        fragment: Any,
        *,
        event_id: str | None = None,
        approved: bool = False,
        approver: str | None = None,
    ) -> dict[str, Any]:
        """Receive the new-segment leg of a correction (any arrival order)."""
        state = self._correction(correction_id)
        if not self._dedupe_event(state, event_id):
            return state.status()
        normalized = normalize_fragment(fragment, self.metric_names)
        state.addition_fragment = normalized
        state.addition_event_id = event_id
        if approved:
            state.addition_approved = True
            state.addition_approver = approver
        return state.status()

    _LEG_ALIASES = {
        "retraction": _RETRACTION_LEG,
        "retract": _RETRACTION_LEG,
        "withdraw": _RETRACTION_LEG,
        "withdrawal": _RETRACTION_LEG,
        "revoke": _RETRACTION_LEG,
        "撤": _RETRACTION_LEG,
        "retraction_leg": _RETRACTION_LEG,
        "addition": _ADDITION_LEG,
        "add": _ADDITION_LEG,
        "append": _ADDITION_LEG,
        "new": _ADDITION_LEG,
        "insert": _ADDITION_LEG,
        "补": _ADDITION_LEG,
        "addition_leg": _ADDITION_LEG,
    }

    def grant_approval(
        self, correction_id: str, leg: str, approver: str = "approver"
    ) -> dict[str, Any]:
        """Grant one of the two approval vouchers.

        ``leg`` is ``"retraction"`` (the withdrawal sheet) or
        ``"addition"`` (the new-segment sheet); common synonyms and the
        Chinese verbs 撤/补 are accepted.
        """
        normalized_leg = self._LEG_ALIASES.get(str(leg).strip().lower(), leg)
        if normalized_leg not in _LEGS:
            raise ValueError(f"leg must be one of {_LEGS} (or a synonym), got {leg!r}")
        state = self._correction(correction_id)
        if normalized_leg == _RETRACTION_LEG:
            state.retraction_approved = True
            state.retraction_approver = approver
        else:
            state.addition_approved = True
            state.addition_approver = approver
        return state.status()

    def grant_both_approvals(
        self, correction_id: str, approvers: tuple[str, str] | str = "approver"
    ) -> dict[str, Any]:
        """Grant both approval vouchers (the two required approval sheets)."""
        if isinstance(approvers, str):
            retraction_approver = addition_approver = approvers
        else:
            retraction_approver, addition_approver = approvers
        self.grant_approval(correction_id, _RETRACTION_LEG, retraction_approver)
        return self.grant_approval(correction_id, _ADDITION_LEG, addition_approver)

    def correction_status(self, correction_id: str) -> dict[str, Any]:
        return self._correction(correction_id).status()

    def release_correction(
        self, correction_id: str | None = None, version_id: str | None = None
    ) -> VersionRecord:
        """Publish the corrected version when both legs and approvals exist.

        Idempotent: releasing an already released correction returns the
        previously confirmed :class:`VersionRecord`.  With ``correction_id``
        omitted, the most recently staged correction is released.
        """
        if correction_id is None:
            if not self._corrections:
                raise ReconciliationError("no correction has been staged")
            correction_id = next(reversed(self._corrections))
        if correction_id not in self._corrections:
            raise ReconciliationError(f"unknown correction {correction_id!r}")
        state = self._corrections[correction_id]
        if state.released_version_id is not None:
            return self._versions_by_id[state.released_version_id]

        blockers = state.blockers()
        if blockers:
            raise ReleaseBlockedError(correction_id, blockers, state.status())

        assert state.retraction_segment_id is not None
        assert state.addition_fragment is not None
        retracted_id = state.retraction_segment_id
        added = state.addition_fragment

        if retracted_id not in self._fragments:
            raise UnknownSegmentError(
                f"retraction targets {retracted_id!r}, which is not part of the "
                f"current confirmed version {self.current_version_id!r}"
            )

        effective = dict(self._fragments)
        del effective[retracted_id]
        if added.fragment_id in effective:
            raise ReconciliationError(
                f"added segment {added.fragment_id!r} already exists in the "
                "confirmed registry; corrections add a new segment"
            )
        effective[added.fragment_id] = added

        self._version_counter += 1
        vid = version_id or f"v{self._version_counter}"
        if vid in self._versions_by_id:
            raise ReconciliationError(f"version {vid!r} already exists")
        parent_id = self.current_version_id
        record = self._build_version_record(
            version_id=vid,
            parent=parent_id,
            kind="correction",
            correction_id=correction_id,
            approvals=(
                (_RETRACTION_LEG, state.retraction_approver),
                (_ADDITION_LEG, state.addition_approver),
            ),
            change={
                "retracted_segment_id": retracted_id,
                "added_segment_id": added.fragment_id,
            },
            fragments=effective,
            slice_info={
                "kind": "correction",
                "correction_id": correction_id,
                "retracted_segment_id": retracted_id,
                "added_segment_id": added.fragment_id,
            },
        )
        self._append_version(record)
        self._fragments = effective
        state.released_version_id = vid
        return record

    def preview_correction(self, correction_id: str) -> ReconciliationReport:
        """Compute the would-be corrected report without publishing it."""
        state = self._correction(correction_id)
        if state.retraction_segment_id is None or state.addition_fragment is None:
            raise ReconciliationError(
                f"correction {correction_id!r} is missing a leg; nothing to preview"
            )
        if state.retraction_segment_id not in self._fragments:
            raise UnknownSegmentError(
                f"retraction targets {state.retraction_segment_id!r} absent from "
                "the current confirmed version"
            )
        effective = dict(self._fragments)
        del effective[state.retraction_segment_id]
        effective[state.addition_fragment] = state.addition_fragment
        record = self._build_version_record(
            version_id=f"preview-{correction_id}",
            parent=self.current_version_id,
            kind="preview",
            correction_id=correction_id,
            approvals=(),
            change=None,
            fragments=effective,
            slice_info={"kind": "preview", "correction_id": correction_id},
        )
        return record.report

    # -- version history and slices ----------------------------------------

    @property
    def versions(self) -> tuple[VersionRecord, ...]:
        return tuple(self._versions)

    @property
    def history(self) -> tuple[VersionRecord, ...]:
        """Append-only confirmed version history (alias of :attr:`versions`)."""
        return tuple(self._versions)

    @property
    def current_version(self) -> VersionRecord:
        if not self._versions:
            raise ReconciliationError("board has no confirmed version yet")
        return self._versions[-1]

    @property
    def current_version_id(self) -> str:
        return self.current_version.version_id

    @property
    def current_report(self) -> ReconciliationReport:
        """The report of the latest confirmed (released) version."""
        return self.current_version.report

    def get_version(self, version_id: str) -> VersionRecord:
        if version_id not in self._versions_by_id:
            raise KeyError(f"unknown version {version_id!r}")
        return self._versions_by_id[version_id]

    def list_version_ids(self) -> list[str]:
        return [record.version_id for record in self._versions]

    def slice_version(
        self,
        version_id: str,
        *,
        devices: Sequence[str] | None = None,
        fragment_ids: Sequence[str] | None = None,
    ) -> ReconciliationReport:
        """Recompute a slice of a confirmed version from compact summaries.

        Per-fragment additive summaries are retained with every version, so
        slicing an old version never needs the raw old rows and always uses
        the same canonical aggregation order.
        """
        record = self.get_version(version_id)
        wanted_devices = set(devices) if devices is not None else None
        wanted_ids = set(fragment_ids) if fragment_ids is not None else None
        merged = MomentSummary()
        selected: list[str] = []
        for fragment_id, device, summary in record.fragment_summaries:
            if wanted_ids is not None and fragment_id not in wanted_ids:
                continue
            if wanted_devices is not None and (
                device is None or device not in wanted_devices
            ):
                continue
            selected.append(fragment_id)
            merged.merge(summary)
        if not selected:
            raise ReconciliationError(
                f"slice of version {version_id!r} matches no fragments "
                f"(devices={devices!r}, fragment_ids={fragment_ids!r})"
            )
        slice_info = {
            "kind": "slice",
            "version_id": version_id,
            "devices": list(devices) if devices is not None else None,
            "fragment_ids": list(fragment_ids) if fragment_ids is not None else None,
            "selected_fragment_ids": sorted(selected),
        }
        selected_set = set(selected)
        slice_digest_payload = {
            "version_id": version_id,
            "slice": slice_info,
            "fragment_summaries": [
                (fragment_id, summary.canonical_dict())
                for fragment_id, _, summary in record.fragment_summaries
                if fragment_id in selected_set
            ],
        }
        return build_report(
            merged,
            self.metric_names,
            version_id=version_id,
            fragment_ids=tuple(sorted(selected)),
            slice_info=slice_info,
            input_digest=sha256_hex(canonical_json(slice_digest_payload)),
        )

    def slice_current(
        self,
        *,
        devices: Sequence[str] | None = None,
        fragment_ids: Sequence[str] | None = None,
    ) -> ReconciliationReport:
        return self.slice_version(
            self.current_version_id, devices=devices, fragment_ids=fragment_ids
        )


# ---------------------------------------------------------------------------
# Disk-backed sealed long scroll
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SegmentManifest:
    seq: int
    segment_id: str
    device: str | None
    file_name: str
    records: int
    summary: MomentSummary
    file_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "segment_id": self.segment_id,
            "device": self.device,
            "file_name": self.file_name,
            "records": self.records,
            "file_digest": self.file_digest,
            "summary": self.summary.canonical_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SegmentManifest":
        return cls(
            seq=int(data["seq"]),
            segment_id=str(data["segment_id"]),
            device=data.get("device"),
            file_name=str(data["file_name"]),
            records=int(data["records"]),
            summary=MomentSummary.from_canonical_dict(data["summary"]),
            file_digest=str(data["file_digest"]),
        )


@dataclass(frozen=True)
class ScrollPage:
    rows: tuple[dict[str, Any], ...]
    next_cursor: str | None
    total_records: int
    limit: int


def _safe_file_stem(segment_id: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(segment_id)).strip("._")
    return stem or "segment"


class ScrollArchive:
    """Append-only disk scroll of sealed segments with bounded residency.

    Each segment is streamed to ``segments/<seq>-<id>.jsonl`` while its
    :class:`MomentSummary` is accumulated in O(1) memory.  A compact
    ``index.jsonl`` records one manifest per sealed segment.  Range stats
    merge manifests only; raw records are read only for paginated queries.
    """

    INDEX_NAME = "index.jsonl"
    SEGMENTS_DIR = "segments"

    def __init__(
        self, path: str | Path | None = None, metric_names: Sequence[str] = ("x", "y")
    ) -> None:
        self.metric_names = tuple(metric_names)
        self.path = Path(path) if path is not None else None
        self.manifests: list[SegmentManifest] = []
        if self.path is not None:
            self.path.mkdir(parents=True, exist_ok=True)
            (self.path / self.SEGMENTS_DIR).mkdir(exist_ok=True)
            index_path = self.path / self.INDEX_NAME
            if index_path.exists():
                with index_path.open("r", encoding="utf-8") as handle:
                    for line in handle:
                        line = line.strip()
                        if line:
                            self.manifests.append(
                                SegmentManifest.from_dict(json.loads(line))
                            )

    @classmethod
    def open(
        cls, path: str | Path, metric_names: Sequence[str] = ("x", "y")
    ) -> "ScrollArchive":
        return cls(path, metric_names=metric_names)

    @property
    def total_records(self) -> int:
        return sum(manifest.records for manifest in self.manifests)

    @property
    def segment_count(self) -> int:
        return len(self.manifests)

    def _next_seq(self) -> int:
        return max((manifest.seq for manifest in self.manifests), default=0) + 1

    def _segment_path(self, manifest: SegmentManifest) -> Path:
        assert self.path is not None
        return self.path / self.SEGMENTS_DIR / manifest.file_name

    def append_rows(
        self,
        segment_id: str,
        rows: Iterable[Any],
        *,
        device: str | None = None,
    ) -> SegmentManifest:
        """Stream ``rows`` into a new sealed segment and return its manifest."""
        if self.path is None:
            raise ReconciliationError(
                "ScrollArchive in memory-only mode cannot archive rows; "
                "pass a directory path"
            )
        if any(manifest.segment_id == segment_id for manifest in self.manifests):
            raise ReconciliationError(
                f"segment {segment_id!r} is already sealed in the scroll"
            )

        seq = self._next_seq()
        file_name = f"{seq:06d}-{_safe_file_stem(segment_id)}.jsonl"
        file_path = self.path / self.SEGMENTS_DIR / file_name
        summary = MomentSummary()
        digest = hashlib.sha256()
        record_count = 0

        with file_path.open("w", encoding="utf-8") as handle:
            for raw_row in rows:
                normalized = normalize_row(raw_row, self.metric_names)
                summary.add_row(normalized)
                record = {
                    "x": canonical_decimal(normalized.first),
                    "y": canonical_decimal(normalized.second),
                    "w": canonical_decimal(normalized.weight),
                }
                if normalized.row_id is not None:
                    record["row_id"] = normalized.row_id
                line = (
                    json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
                )
                handle.write(line)
                digest.update(line.encode("utf-8"))
                record_count += 1

        manifest = SegmentManifest(
            seq=seq,
            segment_id=str(segment_id),
            device=None if device is None else str(device),
            file_name=file_name,
            records=record_count,
            summary=summary,
            file_digest=digest.hexdigest(),
        )
        with (self.path / self.INDEX_NAME).open("a", encoding="utf-8") as index_handle:
            index_handle.write(
                json.dumps(manifest.to_dict(), ensure_ascii=False) + "\n"
            )
            index_handle.flush()
            os.fsync(index_handle.fileno())
        self.manifests.append(manifest)
        return manifest

    # Descriptive alias for streaming ingestion from generators.
    append_stream = append_rows

    def _select_manifests(
        self,
        *,
        segment_ids: Sequence[str] | None = None,
        up_to_seq: int | None = None,
        devices: Sequence[str] | None = None,
    ) -> list[SegmentManifest]:
        wanted_ids = set(segment_ids) if segment_ids is not None else None
        wanted_devices = set(devices) if devices is not None else None
        selected: list[SegmentManifest] = []
        for manifest in self.manifests:
            if up_to_seq is not None and manifest.seq > up_to_seq:
                continue
            if wanted_ids is not None and manifest.segment_id not in wanted_ids:
                continue
            if wanted_devices is not None and (
                manifest.device is None or manifest.device not in wanted_devices
            ):
                continue
            selected.append(manifest)
        return selected

    def stats(
        self,
        *,
        segment_ids: Sequence[str] | None = None,
        up_to_seq: int | None = None,
        devices: Sequence[str] | None = None,
        version_id: str | None = None,
    ) -> ReconciliationReport:
        """Weighted statistics over selected sealed ranges (summaries only)."""
        selected = self._select_manifests(
            segment_ids=segment_ids, up_to_seq=up_to_seq, devices=devices
        )
        if not selected:
            raise ReconciliationError(
                "no sealed segments match the requested scroll range"
            )
        merged = MomentSummary()
        for manifest in selected:
            merged.merge(manifest.summary)
        slice_info = {
            "kind": "scroll_range",
            "segment_ids": [manifest.segment_id for manifest in selected],
            "up_to_seq": up_to_seq,
            "devices": list(devices) if devices is not None else None,
        }
        return build_report(
            merged,
            self.metric_names,
            version_id=version_id,
            fragment_ids=tuple(manifest.segment_id for manifest in selected),
            slice_info=slice_info,
            input_digest=sha256_hex(
                canonical_json(
                    {
                        "scroll": str(self.path),
                        "range": slice_info,
                        "manifests": [m.to_dict() for m in selected],
                    }
                )
            ),
        )

    def iter_records(self) -> Iterator[dict[str, Any]]:
        """Stream every archived record across segment files."""
        for manifest in self.manifests:
            path = self._segment_path(manifest)
            with path.open("r", encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, start=1):
                    line = line.strip()
                    if not line:
                        continue
                    record = json.loads(line)
                    yield {
                        "segment_id": manifest.segment_id,
                        "line_number": line_number,
                        "x": None if record.get("x") is None else Decimal(record["x"]),
                        "y": None if record.get("y") is None else Decimal(record["y"]),
                        "w": Decimal(record.get("w", "1")),
                        **{
                            key: value
                            for key, value in record.items()
                            if key not in ("x", "y", "w")
                        },
                    }

    def read_page(self, *, cursor: str | None = None, limit: int = 100) -> ScrollPage:
        """Read one page of archived records with an opaque line cursor."""
        if limit <= 0:
            raise ValueError("limit must be positive")
        start_seq = self.manifests[0].seq if self.manifests else None
        start_line = 0
        if cursor is not None:
            match = re.fullmatch(r"(\d+):(\d+)", cursor)
            if not match:
                raise ValueError(f"invalid scroll cursor {cursor!r}")
            start_seq, start_line = int(match.group(1)), int(match.group(2))

        pages: list[dict[str, Any]] = []
        next_cursor: str | None = None
        for index, manifest in enumerate(self.manifests):
            if start_seq is not None and manifest.seq < start_seq:
                continue
            path = self._segment_path(manifest)
            with path.open("r", encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, start=1):
                    if line_number <= start_line and manifest.seq == start_seq:
                        continue
                    if not line.strip():
                        continue
                    if len(pages) >= limit:
                        next_cursor = f"{manifest.seq}:{line_number - 1}"
                        break
                    record = json.loads(line)
                    pages.append(
                        {
                            "segment_id": manifest.segment_id,
                            "line_number": line_number,
                            "x": None
                            if record.get("x") is None
                            else Decimal(record["x"]),
                            "y": None
                            if record.get("y") is None
                            else Decimal(record["y"]),
                            "w": Decimal(record.get("w", "1")),
                        }
                    )
            if next_cursor is not None:
                break
            start_line = 0
            start_seq = None
        if len(pages) < limit and next_cursor is None:
            next_cursor = None
        return ScrollPage(
            rows=tuple(pages),
            next_cursor=next_cursor,
            total_records=self.total_records,
            limit=limit,
        )

    def verify_digests(self) -> list[dict[str, Any]]:
        """Re-hash sealed segment files and compare with index digests."""
        results = []
        for manifest in self.manifests:
            digest = hashlib.sha256()
            with self._segment_path(manifest).open("rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            actual = digest.hexdigest()
            results.append(
                {
                    "segment_id": manifest.segment_id,
                    "expected_digest": manifest.file_digest,
                    "actual_digest": actual,
                    "ok": actual == manifest.file_digest,
                }
            )
        return results


# Public aliases with the scenario's domain vocabulary.
ReconciliationBoard = ShiftReconciliationBoard
SegmentArchive = ScrollArchive

__all__ = [
    "SCHEMA_VERSION",
    "Observation",
    "Fragment",
    "NormalizedRow",
    "NormalizedFragment",
    "MomentSummary",
    "MetricSummary",
    "CoObservationSummary",
    "ReconciliationReport",
    "VersionRecord",
    "ShiftReconciliationBoard",
    "ReconciliationBoard",
    "ReconciliationError",
    "ReleaseBlockedError",
    "UnknownSegmentError",
    "ScrollArchive",
    "SegmentArchive",
    "SegmentManifest",
    "ScrollPage",
    "is_missing",
    "to_decimal",
    "round_banker_3",
    "format_reconciled_3",
    "canonical_json",
    "sha256_hex",
    "normalize_row",
    "normalize_fragment",
    "summarize_rows",
    "summarize_fragment",
    "build_report",
    "reconcile_rows",
    "reconcile_fragments",
    "reconcile",
    "weighted_mean",
    "weighted_population_variance",
    "weighted_population_covariance",
    "average_fragment_means_naive",
]
