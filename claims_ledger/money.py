"""Exact money arithmetic for the claims migration ledger.

All ledger amounts are carried as integer cents so that three equal shares of
10.00 yuan can never drift by floating point error and the rounding remainder
is always accounted for exactly.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Union

AmountLike = Union[int, float, str, Decimal, None]

_CENTS = Decimal("100")
_ONE_CENT = Decimal("0.01")


def to_cents(value: AmountLike) -> int:
    """Convert a yuan amount to integer cents.

    ``float`` values are converted through their shortest decimal
    representation (``10.0`` -> ``"10.0"``) so spreadsheet numbers such as
    ``10.0`` map to exactly 1000 cents.  ``None`` means "cell empty" and is
    rejected; callers decide how to handle missing original amounts.
    """
    if value is None:
        raise ValueError("cannot convert an empty amount cell to cents")
    if isinstance(value, bool):
        raise ValueError("boolean is not a money amount")
    if isinstance(value, int):
        return value * 100
    if isinstance(value, Decimal):
        decimal_value = value
    else:
        decimal_value = Decimal(str(value).strip())
    cents = (decimal_value * _CENTS).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(cents)


def cents_to_decimal(cents: int) -> Decimal:
    """Return the exact yuan value of an integer cent amount."""
    return Decimal(cents) / _CENTS


def format_yuan(cents: int) -> str:
    """Format integer cents as a fixed two-decimal yuan string."""
    sign = "-" if cents < 0 else ""
    absolute = abs(int(cents))
    return f"{sign}{absolute // 100}.{absolute % 100:02d}"


def parse_weight(value: object) -> Decimal:
    """Parse a weight cell into an exact :class:`Decimal` ratio factor.

    Accepts numbers, numeric strings and percentage strings (``"50%"``).
    """
    if value is None or value == "":
        raise ValueError("weight cell is empty")
    if isinstance(value, bool):
        raise ValueError("boolean is not a weight")
    if isinstance(value, Decimal):
        text = str(value)
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        text = str(value).strip()
    if text.endswith("%"):
        return Decimal(text[:-1].strip()) / Decimal(100)
    return Decimal(text)
