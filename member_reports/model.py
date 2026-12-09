"""Domain model for member monthly reports across the old and new HR ledgers.

The old ledger issued monthly reports keyed by the original employee number,
grouped at month end. The new ledger tracks a stable identity per person plus
bitemporal position facts: each fact has an effective date (the business date
it applies from) and a confirmation date (when the paperwork was signed off).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Dict, List, Optional, Set


def month_end(month: str) -> date:
    """Business date of a monthly report: the last day of ``YYYY-MM``."""
    year, mon = (int(part) for part in month.split("-"))
    return date(year, mon, calendar.monthrange(year, mon)[1])


class IdentityError(KeyError):
    pass


class IdentityRegistry:
    """Maps display employee numbers to stable identities.

    Relabeling a number (07 shown as 17) keeps the same stable identity and
    leaves an alias so historical records written against the old number
    still resolve to the same person.
    """

    def __init__(self) -> None:
        self._no_to_id: Dict[str, str] = {}
        self._id_to_no: Dict[str, str] = {}
        self._aliases: Dict[str, str] = {}
        self._seq = 0

    def register(self, employee_no: str, stable_id: Optional[str] = None) -> str:
        if employee_no in self._no_to_id:
            return self._no_to_id[employee_no]
        if stable_id is None:
            self._seq += 1
            stable_id = "emp-%06d" % self._seq
        self._no_to_id[employee_no] = stable_id
        self._id_to_no[stable_id] = employee_no
        return stable_id

    def relabel(self, old_no: str, new_no: str) -> str:
        """Show ``old_no`` as ``new_no`` without changing the stable identity."""
        if old_no not in self._no_to_id:
            raise IdentityError(old_no)
        stable_id = self._no_to_id.pop(old_no)
        self._aliases[old_no] = stable_id
        self._no_to_id[new_no] = stable_id
        self._id_to_no[stable_id] = new_no
        return stable_id

    def stable_id_for(self, employee_no: str) -> str:
        if employee_no in self._no_to_id:
            return self._no_to_id[employee_no]
        if employee_no in self._aliases:
            return self._aliases[employee_no]
        raise IdentityError(employee_no)

    def employee_no_for(self, stable_id: str) -> str:
        if stable_id not in self._id_to_no:
            raise IdentityError(stable_id)
        return self._id_to_no[stable_id]

    def knows_number(self, employee_no: str) -> bool:
        return employee_no in self._no_to_id or employee_no in self._aliases


class FactStatus(Enum):
    APPROVED = "approved"  # 已签批
    PENDING = "pending"  # 已收到但待签


@dataclass(frozen=True)
class PositionFact:
    """A single position fact (岗位事实) in the new ledger."""

    stable_id: str
    attribution: str
    effective_date: date  # 生效日
    confirmed_at: Optional[datetime]  # 材料签批日; None while pending
    status: FactStatus
    signature: str  # identifies the position signing, used for dedupe
    received_at: Optional[datetime] = None

    @classmethod
    def approved(
        cls,
        stable_id: str,
        attribution: str,
        effective_date: date,
        confirmed_at: datetime,
        signature: str,
    ) -> "PositionFact":
        return cls(
            stable_id=stable_id,
            attribution=attribution,
            effective_date=effective_date,
            confirmed_at=confirmed_at,
            status=FactStatus.APPROVED,
            signature=signature,
        )

    @classmethod
    def pending(
        cls,
        stable_id: str,
        attribution: str,
        effective_date: date,
        signature: str,
        received_at: Optional[datetime] = None,
    ) -> "PositionFact":
        return cls(
            stable_id=stable_id,
            attribution=attribution,
            effective_date=effective_date,
            confirmed_at=None,
            status=FactStatus.PENDING,
            signature=signature,
            received_at=received_at,
        )


class FactStore:
    """Holds position facts; duplicate position signings add nothing."""

    def __init__(self) -> None:
        self._facts: List[PositionFact] = []
        self._signatures: Set[str] = set()

    def add(self, fact: PositionFact) -> bool:
        """Store a fact. Returns False for a duplicate 岗位签 signature."""
        if fact.signature in self._signatures:
            return False
        self._signatures.add(fact.signature)
        self._facts.append(fact)
        return True

    def approve(self, signature: str, confirmed_at: datetime) -> PositionFact:
        """Sign off a received-but-pending supplement (核准补件)."""
        for index, fact in enumerate(self._facts):
            if fact.signature == signature:
                if fact.status is not FactStatus.PENDING:
                    raise ValueError("fact %r is not pending" % signature)
                approved = PositionFact.approved(
                    stable_id=fact.stable_id,
                    attribution=fact.attribution,
                    effective_date=fact.effective_date,
                    confirmed_at=confirmed_at,
                    signature=fact.signature,
                )
                self._facts[index] = approved
                return approved
        raise KeyError(signature)

    def pending(self) -> List[PositionFact]:
        """Received-but-unsigned materials, queryable on their own."""
        return [f for f in self._facts if f.status is FactStatus.PENDING]

    def approved(self) -> List[PositionFact]:
        return [f for f in self._facts if f.status is FactStatus.APPROVED]

    def stable_ids(self) -> Set[str]:
        return {f.stable_id for f in self._facts}

    def attribution_at(self, stable_id: str, business_date: date, as_of: datetime) -> Optional[str]:
        """Attribution confirmed at or before ``as_of`` and effective on ``business_date``."""
        best: Optional[PositionFact] = None
        for fact in self._facts:
            if fact.status is not FactStatus.APPROVED:
                continue
            if fact.stable_id != stable_id:
                continue
            assert fact.confirmed_at is not None
            if fact.confirmed_at > as_of:
                continue
            if fact.effective_date > business_date:
                continue
            if best is None or (fact.effective_date, fact.confirmed_at) > (
                best.effective_date,
                best.confirmed_at or datetime.min,
            ):
                best = fact
        return best.attribution if best is not None else None
