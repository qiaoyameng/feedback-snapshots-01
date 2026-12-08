"""Money helpers. All amounts are two-decimal text on the wire and ``Decimal``
in memory, so one cent is an exact quantity and float rounding never occurs."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def quantize(value: Decimal | str | int) -> Decimal:
    """Quantize to two decimal places using half-up rounding."""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)
