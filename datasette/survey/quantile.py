"""Weighted nearest-rank quantiles for the regional survey reports.

The survey contract is intentionally small and exact:

* Observation values are legal only inside the closed range ``[0, 100]``.
* A value of ``0`` is a real observation and must stay in the ranking.
* A weight of ``0`` is an official weight and the ballot still counts as
  received; it simply contributes no weighted mass to a quantile.
* Quantiles use the nearest-rank rule on the weighted empirical cumulative
  distribution (no interpolation), so every published P50/P95 is one of the
  confirmed observation values.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

LEGAL_VALUE_MIN = 0.0
LEGAL_VALUE_MAX = 100.0

P50 = 0.5
P95 = 0.95

#: Quantiles published by every regional report.
PUBLISHED_QUANTILES: tuple[tuple[str, float], ...] = (("p50", P50), ("p95", P95))

_RANK_EPSILON = 1e-12


def normalize_number(value: float | int | None, digits: int = 9) -> float | int | None:
    """Round binary float dust away; return int for integral values."""
    if value is None:
        return None
    rounded = round(float(value), digits)
    return int(rounded) if float(rounded).is_integer() else rounded


def is_legal_value(value: object) -> bool:
    """Return True when ``value`` is a finite number inside ``[0, 100]``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = float(value)
    return math.isfinite(number) and LEGAL_VALUE_MIN <= number <= LEGAL_VALUE_MAX


def coerce_weight(weight: object) -> float:
    """Coerce an official weight to a non-negative float."""
    if weight is None:
        return 0.0
    number = float(weight)  # type: ignore[arg-type]
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"official weight must be a non-negative number, got {weight!r}")
    return number


def weighted_nearest_rank(
    observations: Iterable[tuple[float, float]],
    quantile: float,
) -> float | None:
    """Return the weighted nearest-rank quantile.

    ``observations`` is an iterable of ``(value, weight)`` pairs.  Rows with a
    zero (or missing) weight carry no rank mass and are skipped for the
    crossing, though their values remain part of the caller's evidence.

    The rank target is ``quantile * total_weight``; the returned value is the
    value of the first ascending observation whose cumulative weight reaches
    that target.  With ``quantile == 1`` this is the largest value carrying
    positive weight.  Returns ``None`` when there is no positive weighted
    mass (for example every confirmed weight is zero).
    """
    if not 0.0 < quantile <= 1.0:
        raise ValueError(f"quantile must be in (0, 1], got {quantile!r}")

    ranked: list[tuple[float, float]] = []
    total_weight = 0.0
    for raw_value, raw_weight in observations:
        weight = coerce_weight(raw_weight)
        if weight <= 0.0:
            continue
        value = float(raw_value)
        if not math.isfinite(value):
            raise ValueError(f"observation value must be finite, got {raw_value!r}")
        ranked.append((value, weight))
        total_weight += weight

    if not ranked or total_weight <= 0.0:
        return None

    ranked.sort(key=lambda item: (item[0], item[1]))
    target = quantile * total_weight
    cumulative = 0.0
    for value, weight in ranked:
        cumulative += weight
        if cumulative + _RANK_EPSILON >= target:
            return value
    return ranked[-1][0]


def published_quantiles(
    observations: Sequence[tuple[float, float]] | Iterable[tuple[float, float]],
) -> dict[str, float | None]:
    """Compute ``{"p50": ..., "p95": ...}`` with the shared rank rule."""
    materialized = list(observations)
    return {
        name: weighted_nearest_rank(materialized, quantile)
        for name, quantile in PUBLISHED_QUANTILES
    }


def quantile_interval_with_missing(
    confirmed: Sequence[tuple[float, float]],
    missing_weights: Sequence[float],
) -> dict[str, list[float | None]]:
    """Bound the frame quantile when non-respondent values are unknown.

    Missing reports have known official weights but no determinate value.  The
    lower bound places every missing observation at the legal minimum (0);
    the upper bound places them at the legal maximum (100).  The missing
    weights move the rank targets and therefore the interval width, but no
    definite value is invented for them.
    """
    lower_observations = list(confirmed) + [
        (LEGAL_VALUE_MIN, weight) for weight in missing_weights
    ]
    upper_observations = list(confirmed) + [
        (LEGAL_VALUE_MAX, weight) for weight in missing_weights
    ]
    result: dict[str, list[float | None]] = {}
    for name, quantile in PUBLISHED_QUANTILES:
        lower = weighted_nearest_rank(lower_observations, quantile)
        upper = weighted_nearest_rank(upper_observations, quantile)
        result[name] = [lower, upper]
    return result
