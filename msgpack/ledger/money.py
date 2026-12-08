"""Exact money encoding for the signed monthly ledger.

Legacy MessagePack ledgers encode an amount in one of two forms:

* integer cents (a MessagePack int), e.g. ``12345`` means 123.45 yuan;
* decimal yuan text (a MessagePack str), e.g. ``"123.45"``.

Both forms collapse to one exact integer cent value, so the adoption rule
and the canonical re-publication never depend on floating point arithmetic.
"""

from decimal import Decimal, InvalidOperation
import re

CENTS = "cents"
YUAN_TEXT = "yuan_text"
_PLAIN_DECIMAL = re.compile(r"^-?\d+(?:\.\d{1,2})?$")


def canonical_yuan_text(cents):
    """Return the canonical decimal-yuan text for an integer cent value."""
    return str(Decimal(int(cents)) / 100)


def decode_amount(value):
    """Decode a legacy amount to ``(kind, cents)``.

    ``kind`` is :data:`CENTS` or :data:`YUAN_TEXT`.  Text amounts must use
    canonical fixed-point notation with cent precision; scientific notation,
    padding zeroes, underscores, signs and non-finite values are rejected so
    that one logical amount has exactly one accepted text spelling.
    """
    if isinstance(value, bool):
        raise ValueError("boolean is not an amount")
    if isinstance(value, int):
        return CENTS, int(value)
    if isinstance(value, str):
        if not _PLAIN_DECIMAL.match(value):
            raise ValueError(f"non-canonical yuan text: {value!r}")
        try:
            decimal = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f"invalid yuan text: {value!r}") from exc
        scaled = decimal * 100
        cents = int(scaled)
        return YUAN_TEXT, cents
    raise ValueError(f"unsupported amount encoding: {type(value).__name__}")


def amount_cents(value):
    """Return the exact integer cent value of a legacy amount."""
    return decode_amount(value)[1]
