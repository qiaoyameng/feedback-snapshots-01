"""Core data types used by the daily pivot report."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


_CENT = Decimal("0.01")


def as_money(value: Any) -> Decimal:
    """Convert a value to a two-decimal ``Decimal`` without using binary floats."""
    if isinstance(value, Decimal):
        amount = value
    else:
        amount = Decimal(str(value))
    try:
        return amount.quantize(_CENT)
    except InvalidOperation as exc:  # pragma: no cover - defensive
        raise ValueError(f"Invalid monetary amount: {value!r}") from exc


def money_text(value: Any) -> str:
    return format(as_money(value), "f")


def _slug(value: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in value)
    return safe or "empty"


@dataclass(frozen=True)
class CellKey:
    """A region x expense-type pivot cell."""

    region: str
    expense_type: str

    @property
    def label(self) -> str:
        return f"{self.region}/{self.expense_type}"

    @property
    def slug(self) -> str:
        return f"cell_{_slug(self.region)}__{_slug(self.expense_type)}"

    def to_json(self) -> dict[str, str]:
        return {"region": self.region, "expense_type": self.expense_type}


@dataclass(frozen=True)
class Transaction:
    """One confirmed version of an accounting entry.

    ``revision`` expresses business confirmation order for the same
    ``entry_id``.  The highest revision wins.  ``confirmed_at`` is only a
    tie-breaker for equal revisions.
    """

    entry_id: str
    revision: int
    region: str
    expense_type: str
    amount: Decimal
    store_id: str = ""
    kind: str = "charge"
    reversal_of: str | None = None
    confirmed_at: float = 0.0
    raw_id: str = ""

    def __post_init__(self) -> None:
        if not self.entry_id:
            raise ValueError("entry_id must not be empty")
        if self.revision < 1:
            raise ValueError("revision must be >= 1")
        if not self.region or not self.expense_type:
            raise ValueError("region and expense_type must not be empty")
        if self.kind not in {"charge", "reversal"}:
            raise ValueError("kind must be 'charge' or 'reversal'")
        object.__setattr__(self, "amount", as_money(self.amount))

    @property
    def cell(self) -> CellKey:
        return CellKey(self.region, self.expense_type)

    @property
    def is_reversal(self) -> bool:
        return self.kind == "reversal"

    @property
    def is_valid_transaction(self) -> bool:
        """A non-zero, non-reversal contribution.

        This is what separates a cell that never had a valid transaction
        from a cell whose transactions net to zero through offsets.
        """
        return not self.is_reversal and self.amount != 0

    def as_dependency(self) -> tuple[str, int, str, str, str, str, str]:
        """A stable, hashable representation used as a Joblib cache key."""
        return (
            self.entry_id,
            self.revision,
            self.store_id,
            self.region,
            self.expense_type,
            money_text(self.amount),
            self.kind,
        )

    @classmethod
    def from_dependency(cls, dependency: tuple[Any, ...]) -> Transaction:
        entry_id, revision, store_id, region, expense_type, amount, kind = dependency
        return cls(
            entry_id=entry_id,
            revision=int(revision),
            store_id=store_id,
            region=region,
            expense_type=expense_type,
            amount=Decimal(amount),
            kind=kind,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "revision": self.revision,
            "store_id": self.store_id,
            "region": self.region,
            "expense_type": self.expense_type,
            "amount": money_text(self.amount),
            "kind": self.kind,
            "reversal_of": self.reversal_of,
            "confirmed_at": self.confirmed_at,
            "raw_id": self.raw_id,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Transaction:
        return cls(
            entry_id=data["entry_id"],
            revision=int(data["revision"]),
            store_id=data.get("store_id", ""),
            region=data["region"],
            expense_type=data["expense_type"],
            amount=Decimal(data["amount"]),
            kind=data.get("kind", "charge"),
            reversal_of=data.get("reversal_of"),
            confirmed_at=float(data.get("confirmed_at", 0.0)),
            raw_id=data.get("raw_id", ""),
        )

    def contribution_json(self) -> dict[str, Any]:
        data = self.to_json()
        data["cell"] = self.cell.label
        return data


@dataclass(frozen=True)
class Metric:
    """A cached value in the report.

    Supported kinds:

    ``cell``   a single region/expense-type cell
    ``region`` the subtotal of one region
    ``type``   the subtotal of one expense type
    ``grand``  the overall total
    """

    kind: str
    region: str | None = None
    expense_type: str | None = None

    def __post_init__(self) -> None:
        if self.kind == "cell":
            if self.region is None or self.expense_type is None:
                raise ValueError("cell metrics need region and expense_type")
        elif self.kind == "region":
            if self.region is None:
                raise ValueError("region metrics need region")
        elif self.kind == "type":
            if self.expense_type is None:
                raise ValueError("type metrics need expense_type")
        elif self.kind == "grand":
            pass
        else:  # pragma: no cover - defensive
            raise ValueError(f"Unknown metric kind: {self.kind!r}")

    @classmethod
    def cell_metric(cls, region: str, expense_type: str) -> Metric:
        return cls("cell", region, expense_type)

    @classmethod
    def region_metric(cls, region: str) -> Metric:
        return cls("region", region, None)

    @classmethod
    def type_metric(cls, expense_type: str) -> Metric:
        return cls("type", None, expense_type)

    @classmethod
    def grand_metric(cls) -> Metric:
        return cls("grand")

    @property
    def label(self) -> str:
        if self.kind == "cell":
            return f"cell:{self.region}/{self.expense_type}"
        if self.kind == "region":
            return f"region:{self.region}"
        if self.kind == "type":
            return f"type:{self.expense_type}"
        return "grand:total"

    @property
    def slug(self) -> str:
        if self.kind == "cell":
            return CellKey(self.region, self.expense_type).slug
        if self.kind == "region":
            return f"region_{_slug(self.region)}"
        if self.kind == "type":
            return f"type_{_slug(self.expense_type)}"
        return "grand_total"

    def cache_args(self) -> tuple[str, str, str]:
        return (self.kind, self.region or "", self.expense_type or "")

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "region": self.region,
            "expense_type": self.expense_type,
            "label": self.label,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Metric:
        return cls(data["kind"], data.get("region"), data.get("expense_type"))
