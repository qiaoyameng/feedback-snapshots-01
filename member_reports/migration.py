"""Migration from the old ledger's monthly issuances to the new ledger.

The migration imports the old archive as baseline facts, then re-reads only
the months that actually changed: a month is re-read only when an approved
supplement was confirmed after that month's issuance and takes effect within
that month. Switchover is atomic — interim versions are built first and
activated in a single step — so an interrupted migration leaves the complete
old versions fully usable.
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, List, Optional

from .model import PositionFact, month_end
from .service import InterimVersion, ReportService


class Migration:
    def __init__(
        self,
        service: ReportService,
        months: Optional[Iterable[str]] = None,
        as_of: Optional[datetime] = None,
    ) -> None:
        self.service = service
        self.months: List[str] = sorted(months if months is not None else service._issuance_by_month.keys())
        self.as_of = as_of or datetime.now()
        self._committed = False
        self._aborted = False

    # -- baseline -------------------------------------------------------------

    def import_baseline(self, confirmed_at: Optional[datetime] = None) -> int:
        """Import every old-ledger issuance entry as an initial approved fact.

        Returns the number of person-records read — a full-archive migration
        reads the entire archive exactly once.
        """
        confirmed_at = confirmed_at or self.as_of
        read = 0
        for month in self.months:
            issuance = self.service.issuance_for(month)
            business_date = issuance.business_date
            for entry in issuance.entries:
                stable_id = self.service.identities.stable_id_for(entry.employee_no)
                self.service.facts.add(
                    PositionFact.approved(
                        stable_id=stable_id,
                        attribution=entry.attribution,
                        effective_date=business_date,
                        confirmed_at=confirmed_at,
                        signature="baseline:%s:%s" % (month, entry.employee_no),
                    )
                )
                read += 1
        return read

    # -- incremental re-read planning ------------------------------------------

    def reread_months(self) -> List[str]:
        """Months that must be re-read: those with an approved supplement
        confirmed after the original issuance and effective within the month."""
        months = []
        for month in self.months:
            issuance = self.service.issuance_for(month)
            for fact in self.service.facts.approved():
                if fact.signature.startswith("baseline:"):
                    continue
                assert fact.confirmed_at is not None
                if fact.confirmed_at > issuance.issued_at and month_end(month).strftime("%Y-%m") == fact.effective_date.strftime("%Y-%m"):
                    months.append(month)
                    break
        return months

    def reread_count(self) -> int:
        """Person-records actually re-read by an incremental migration."""
        return sum(self.service.issuance_for(month).denominator for month in self.reread_months())

    def full_archive_count(self) -> int:
        """Person-records a full-archive migration would have to re-read."""
        return sum(self.service.issuance_for(month).denominator for month in self.months)

    # -- switchover --------------------------------------------------------------

    def commit(self) -> List[InterimVersion]:
        """Atomically switch re-read months to their interim versions.

        All interim versions are built before any activation, so a failure
        part-way leaves every month on its complete old version.
        """
        if self._aborted:
            raise RuntimeError("migration was aborted")
        versions = [self.service.issue_interim(month, self.as_of) for month in self.reread_months()]
        self.service.activate_all({v.month: v.version_id for v in versions})
        self._committed = True
        return versions

    def abort(self) -> None:
        """Interrupt the migration: nothing is activated, old versions stay."""
        self._aborted = True

    @property
    def committed(self) -> bool:
        return self._committed

    @property
    def aborted(self) -> bool:
        return self._aborted
