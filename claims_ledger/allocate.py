"""Weighted allocation with exact cent balancing.

The migration rule is a largest-remainder (Hamilton) apportionment in integer
cents:

* every detail first receives the floor of its exact proportional share;
* the remaining cents are distributed one by one to the lines with the
  largest fractional remainder;
* when fractional remainders tie (the common case of equal weights), the
  extra cent goes to the earliest detail in source-sheet order.

For the headline case -- 10.00 yuan across three equal weights -- the result
is therefore ``3.34 / 3.33 / 3.33`` and the single residual cent is booked to
the first (topmost) source detail.  The allocated amounts always sum to the
original amount exactly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Sequence

from .money import format_yuan, parse_weight, to_cents


class ZeroWeightGroupError(ValueError):
    """Raised when a group's weights sum to zero.

    A formal approval that sets every weight to zero is a suspension signal,
    not an instruction to divide by zero or book zero shares silently.
    """


@dataclass(frozen=True)
class Allocation:
    """Result of splitting one source amount across weighted details."""

    total_cents: int
    weights: tuple[Fraction, ...]
    amounts_cents: tuple[int, ...]
    extra_cents: tuple[int, ...]
    tail_indices: tuple[int, ...] = field(default_factory=tuple)

    @property
    def tail_index(self) -> int | None:
        """Primary residual-cent beneficiary: the earliest extra-cent line."""
        return self.tail_indices[0] if self.tail_indices else None

    @property
    def sum_cents(self) -> int:
        return sum(self.amounts_cents)

    def yuan(self) -> list[str]:
        return [format_yuan(cents) for cents in self.amounts_cents]

    def as_dict(self) -> dict:
        return {
            "total_yuan": format_yuan(self.total_cents),
            "weights": [str(weight) for weight in self.weights],
            "amounts_yuan": self.yuan(),
            "amounts_cents": list(self.amounts_cents),
            "tail_indices": list(self.tail_indices),
            "tail_index": self.tail_index,
            "balanced": self.sum_cents == self.total_cents,
        }


def _weights_as_fractions(weights: Sequence[object]) -> tuple[Fraction, ...]:
    fractions: list[Fraction] = []
    for weight in weights:
        decimal_weight = parse_weight(weight)
        if decimal_weight < 0:
            raise ValueError("weights must not be negative")
        fractions.append(Fraction(decimal_weight))
    return tuple(fractions)


def allocate_cents(
    total_cents: int,
    weights: Sequence[object],
) -> Allocation:
    """Split ``total_cents`` across ``weights`` without losing a cent."""
    if total_cents < 0:
        raise ValueError("source amount must not be negative")
    if not weights:
        raise ValueError("an allocation group needs at least one detail")

    weight_fractions = _weights_as_fractions(weights)
    weight_sum = sum(weight_fractions, Fraction(0))
    if weight_sum == 0:
        raise ZeroWeightGroupError("all weights are zero; group must be suspended")

    count = len(weight_fractions)
    exact_shares = [
        Fraction(total_cents) * weight / weight_sum for weight in weight_fractions
    ]
    floors = [share.numerator // share.denominator for share in exact_shares]
    remainder = total_cents - sum(floors)

    fractional_parts = [
        share - floor for share, floor in zip(exact_shares, floors)
    ]
    order = sorted(
        range(count),
        key=lambda index: (-fractional_parts[index], index),
    )

    extra = [0] * count
    for position in range(remainder):
        extra[order[position]] += 1

    amounts = tuple(floor + bonus for floor, bonus in zip(floors, extra))
    extra_tuple = tuple(extra)
    tail_indices = tuple(
        index for index, bonus in enumerate(extra) if bonus > 0
    )

    allocation = Allocation(
        total_cents=total_cents,
        weights=weight_fractions,
        amounts_cents=amounts,
        extra_cents=extra_tuple,
        tail_indices=tail_indices,
    )
    if allocation.sum_cents != total_cents:
        raise RuntimeError("allocation failed to balance exactly")
    return allocation


def allocate_yuan(total_yuan: object, weights: Sequence[object]) -> list[str]:
    """Convenience wrapper returning fixed two-decimal yuan strings."""
    return allocate_cents(to_cents(total_yuan), weights).yuan()
