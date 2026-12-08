"""Unit-aware physical quantities for the v1/v2 metering coexistence.

The old interface sends a flat gram count (``grams``).  The new interface sends
an amount-style sub-object (``quantity: {"amount": ..., "unit": ...}``).  Both
describe the same physical mass, so every wire value is normalized to a
canonical :class:`Quantity` expressed in grams with :class:`decimal.Decimal`
conversion factors -- never through binary floats.

The canonical gram value is the only value the reconciliation layer trusts.
Changing a *display* unit (``g`` -> ``kg`` -> ``lb``) only changes how the
canonical value is rendered; it can never change the stored mass.  That is the
root-cause fix for the incident where a display-unit change made the old side
read back a fraction of the real stock.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, getcontext
from enum import StrEnum
from typing import Any

getcontext().prec = 48

#: Memory/performance guards shared by the migration tooling.
MIB = 1024 * 1024
RETRY_EXTRA_PEAK_LIMIT_BYTES = 64 * MIB
OLD_REQUEST_P95_OVERHEAD_LIMIT = 1.20


class QuantityError(ValueError):
    """Raised when a wire quantity cannot be interpreted as a physical mass."""


class Unit(StrEnum):
    """Mass units understood by both generations of the interface."""

    MILLIGRAM = "mg"
    GRAM = "g"
    KILOGRAM = "kg"
    TONNE = "t"
    POUND = "lb"
    OUNCE = "oz"


#: Exact Decimal factor converting one unit into grams.
TO_GRAMS: dict[Unit, Decimal] = {
    Unit.MILLIGRAM: Decimal("0.001"),
    Unit.GRAM: Decimal(1),
    Unit.KILOGRAM: Decimal(1000),
    Unit.TONNE: Decimal(1000000),
    Unit.POUND: Decimal("453.59237"),
    Unit.OUNCE: Decimal("28.349523125"),
}

_UNIT_ALIASES: dict[str, Unit] = {unit.value: unit for unit in Unit}
_UNIT_ALIASES.update(
    {
        "gram": Unit.GRAM,
        "grams": Unit.GRAM,
        "g": Unit.GRAM,
        "公克": Unit.GRAM,
        "克": Unit.GRAM,
        "kilogram": Unit.KILOGRAM,
        "kilograms": Unit.KILOGRAM,
        "kilos": Unit.KILOGRAM,
        "kgs": Unit.KILOGRAM,
        "kg": Unit.KILOGRAM,
        "公斤": Unit.KILOGRAM,
        "千克": Unit.KILOGRAM,
        "milligram": Unit.MILLIGRAM,
        "milligrams": Unit.MILLIGRAM,
        "milligramme": Unit.MILLIGRAM,
        "mg": Unit.MILLIGRAM,
        "毫克": Unit.MILLIGRAM,
        "tonne": Unit.TONNE,
        "tonnes": Unit.TONNE,
        "metric ton": Unit.TONNE,
        "吨": Unit.TONNE,
        "pound": Unit.POUND,
        "pounds": Unit.POUND,
        "lb": Unit.POUND,
        "lbs": Unit.POUND,
        "磅": Unit.POUND,
        "ounce": Unit.OUNCE,
        "ounces": Unit.OUNCE,
        "oz": Unit.OUNCE,
        "盎司": Unit.OUNCE,
    }
)


def coerce_decimal(value: Any, *, field: str = "amount") -> Decimal:
    """Coerce a JSON/Python scalar to an exact :class:`Decimal`.

    Floats are converted through ``str`` so that ``1.25`` stays ``1.25`` and
    binary artifacts such as ``0.30000000000000004`` only appear when the wire
    itself carried that textual form.
    """
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, bool):
        raise QuantityError(f"{field} must be a number, got boolean")
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        result = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise QuantityError(f"{field} is empty")
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise QuantityError(f"{field} is not a valid number: {value!r}") from exc
    else:
        raise QuantityError(f"{field} has unsupported type {type(value).__name__}")
    if result.is_nan() or result.is_infinite():
        raise QuantityError(f"{field} must be finite, got {value!r}")
    if result < 0:
        raise QuantityError(f"{field} must be non-negative, got {value!r}")
    return result


def parse_unit(raw: Any) -> Unit:
    """Parse a unit code or localized alias into a :class:`Unit`."""
    if isinstance(raw, Unit):
        return raw
    if not isinstance(raw, str):
        raise QuantityError(f"unit must be a string, got {type(raw).__name__}")
    key = raw.strip().lower()
    try:
        return _UNIT_ALIASES[key]
    except KeyError as exc:
        supported = ", ".join(sorted({u.value for u in Unit}))
        raise QuantityError(
            f"unknown unit {raw!r}; supported units: {supported}"
        ) from exc


def clean_decimal(value: Decimal) -> Decimal:
    """Drop redundant trailing zeros while keeping zero canonical."""
    if value == 0:
        return Decimal(0)
    return value.normalize()


def plain_str(value: Decimal) -> str:
    """Render a Decimal without scientific notation (``1000`` not ``1E+3``)."""
    return format(value, "f")


@dataclass(frozen=True)
class Quantity:
    """A physical mass with its original unit.

    Use :meth:`to_grams` for the canonical representation and :meth:`as_unit`
    for display rendering.  Equality of physical quantities is established via
    :meth:`equivalent`, never by comparing raw ``amount`` values across units.
    """

    amount: Decimal
    unit: Unit

    def __init__(self, amount: Any, unit: Any = Unit.GRAM) -> None:
        object.__setattr__(self, "amount", clean_decimal(coerce_decimal(amount)))
        object.__setattr__(self, "unit", parse_unit(unit))

    def to_grams(self) -> Decimal:
        """Return the exact mass in canonical grams."""
        return self.amount * TO_GRAMS[self.unit]

    def canonical(self) -> Quantity:
        """Return the same physical quantity expressed in grams."""
        return Quantity(self.to_grams(), Unit.GRAM)

    def as_unit(self, unit: Unit | str) -> Quantity:
        """Render the same physical quantity in ``unit`` (display conversion)."""
        target = parse_unit(unit)
        return Quantity(self.to_grams() / TO_GRAMS[target], target)

    def equivalent(
        self,
        other: Quantity,
        *,
        rel_tol: Decimal = Decimal("1e-12"),
        abs_tol: Decimal = Decimal(0),
    ) -> bool:
        """Return whether two quantities are the same physical mass.

        Exact Decimal unit factors make metric round-trips exact; the tiny
        relative tolerance only absorbs rounding in externally supplied data.
        """
        left = self.to_grams()
        right = other.to_grams()
        difference = abs(left - right)
        scale = max(abs(left), abs(right), Decimal(1))
        return difference <= abs_tol or difference <= rel_tol * scale

    def wire(self) -> dict[str, str]:
        """Return the new-interface sub-object form (string amount, exact)."""
        return {"amount": plain_str(self.amount), "unit": self.unit.value}

    def __str__(self) -> str:
        return f"{self.amount} {self.unit.value}"


def quantity_from_wire(payload: Mapping[str, Any]) -> Quantity:
    """Parse a v2 ``quantity`` sub-object such as ``{"amount": 1.25, "unit": "kg"}``.

    ``value``/``uom`` are accepted as tolerant aliases for ``amount``/``unit``.
    """
    if not isinstance(payload, Mapping):
        raise QuantityError("quantity must be an object with 'amount' and 'unit'")
    amount_raw = payload.get("amount", payload.get("value"))
    unit_raw = payload.get("unit", payload.get("uom"))
    if amount_raw is None:
        raise QuantityError("quantity.amount is required")
    if unit_raw is None:
        raise QuantityError("quantity.unit is required")
    return Quantity(amount_raw, unit_raw)


def grams_quantity(raw: Any) -> Quantity:
    """Build a canonical gram quantity from a v1 flat ``grams`` value."""
    return Quantity(raw, Unit.GRAM)


def grams_as_native(value: Decimal | None) -> int | float | None:
    """Render canonical grams as a native JSON number for old-style reports."""
    if value is None:
        return None
    if value == value.to_integral_value():
        return int(value)
    return float(value)
