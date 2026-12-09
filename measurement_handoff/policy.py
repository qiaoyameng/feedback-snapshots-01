"""Alarm-range / ingestion policy and exact numeric evidence helpers.

The policy is expressed with :class:`decimal.Decimal` so that Decimal128
boundary values are compared exactly (no float pre-rounding).  When a stage
only carries a binary64 value, :func:`float_rounding_envelope` computes the
sound interval of original values that could have produced it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal

from .model import Decision


@dataclass(frozen=True)
class RangePolicy:
    """Certified accepted band for a measurement field.

    Defaults model the narrative incident: the temperature-style measurement
    is ingestible only inside the inclusive band ``[0, 100]``.  Two originals
    sit on opposite sides of the upper boundary and collapse to ``100.0`` in
    the plain-JSON path.
    """

    field: str = "temperature_c"
    min_value: Decimal = Decimal(0)
    max_value: Decimal = Decimal(100)
    min_inclusive: bool = True
    max_inclusive: bool = True

    def evaluate(self, value: Decimal) -> tuple[Decision, str]:
        """Return the ingestion decision for an exact decimal value."""
        if self.min_inclusive:
            if value < self.min_value:
                return Decision.REJECTED_OUT_OF_RANGE, (
                    f"{value} below inclusive minimum {self.min_value}"
                )
        elif value <= self.min_value:
            return Decision.REJECTED_OUT_OF_RANGE, (
                f"{value} at/below exclusive minimum {self.min_value}"
            )

        if self.max_inclusive:
            if value > self.max_value:
                return Decision.REJECTED_OUT_OF_RANGE, (
                    f"{value} above inclusive maximum {self.max_value}"
                )
        elif value >= self.max_value:
            return Decision.REJECTED_OUT_OF_RANGE, (
                f"{value} at/above exclusive maximum {self.max_value}"
            )
        return Decision.ACCEPTED, f"{value} within [{self.min_value}, {self.max_value}]"


DEFAULT_POLICY = RangePolicy()


def decimal_from_float(value: float) -> Decimal:
    """Exact Decimal value of a binary64 float (not its short repr)."""
    return Decimal.from_float(value)


def is_negative_zero_decimal(value: Decimal) -> bool:
    return value == 0 and value.is_signed()


def is_negative_zero_float(value: float) -> bool:
    return value == 0.0 and math.copysign(1.0, value) < 0.0


def numeric_key(value: Decimal) -> str:
    """Exact canonical string key for numeric endpoint grouping.

    Trailing zeros are stripped textually (never via ``Decimal.normalize``,
    which rounds under the active context precision and would merge distinct
    Decimal128 values with more than 28 significant digits).  The sign of
    signed zero is retained here and also flagged separately via
    ``negative_zero``; every occurrence still gets its own ledger row.
    """
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def decimal_text(value: Decimal) -> str:
    """Stable plain decimal text without scientific notation."""
    return format(value, "f")


def float_rounding_envelope(value: float) -> tuple[Decimal, Decimal]:
    """Half-ULP envelope of a binary64 value under nearest rounding.

    Every real number whose correctly-rounded binary64 result is ``value``
    lies inside (modulo tie-to-even boundary details, which only shrink the
    set) ``[v - ulp(v)/2, v + ulp(v)/2]``.  Zero is handled separately so the
    subnormal ULP does not produce a hundreds-of-digits envelope.
    """
    exact = decimal_from_float(value)
    if value == 0.0:
        return Decimal("-0"), Decimal(0)
    half_ulp = Decimal(math.ulp(value)) / Decimal(2)
    return exact - half_ulp, exact + half_ulp


_TOKEN_RE = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
# Keywords that introduce the *measurement* value on a display receipt.
_RECEIPT_KEYWORD_RE = re.compile(
    r"(?:读数|测量值|显示|value)\s*[=:]?\s*(" + _TOKEN_RE + r")",
    re.IGNORECASE,
)


def parse_display_token(text: str) -> Decimal | None:
    """Extract the claimed measurement decimal from a display receipt.

    The measurement is taken from a keyword-introduced position (``读数=…``,
    ``读数 …``, ``测量值 …``, ``显示 …``, ``value=…``) so that receipt
    references and dates such as ``#R-009`` or ``2026-11-30`` are not mistaken
    for the reading.  A receipt with no keyword-delimited number yields
    ``None`` (it stays an unparsed display receipt).  The result is only a
    *claimed display value*; the receipt is never promoted to a BSON type.
    """
    if not text:
        return None
    match = _RECEIPT_KEYWORD_RE.search(text)
    token = match.group(1) if match else None
    if token is None:
        return None
    try:
        return Decimal(token)
    except Exception:  # pragma: no cover - defensive
        return None
