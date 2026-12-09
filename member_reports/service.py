"""Report issuance, pinned bookmarks and version diffing.

A monthly issuance is an immutable snapshot: once issued, its attribution,
roster and denominator never change, and bookmarks issued against it keep
opening exactly that version. Interim versions are derived from the
bitemporal fact store at a new issuance moment. Switching the active version
for a month never rewrites or removes an existing version, so pages already
open, their follow-on pages and any export stay on the same version.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Tuple, Union

from .model import FactStore, IdentityRegistry, PositionFact, month_end


@dataclass(frozen=True)
class IssuanceEntry:
    employee_no: str
    attribution: str


class ReportVersion:
    """Common read interface for issued monthly reports."""

    kind = "version"

    def __init__(
        self,
        version_id: str,
        month: str,
        issued_at: datetime,
        entries: Iterable[IssuanceEntry],
    ) -> None:
        self.version_id = version_id
        self.month = month
        self.issued_at = issued_at
        self._entries: Tuple[IssuanceEntry, ...] = tuple(entries)

    @property
    def business_date(self) -> date:
        return month_end(self.month)

    @property
    def entries(self) -> Tuple[IssuanceEntry, ...]:
        return self._entries

    @property
    def roster(self) -> List[str]:
        return [entry.employee_no for entry in self._entries]

    @property
    def denominator(self) -> int:
        return len(self._entries)

    def attribution_of(self, employee_no: str) -> Optional[str]:
        for entry in self._entries:
            if entry.employee_no == employee_no:
                return entry.attribution
        return None


class MonthlyIssuance(ReportVersion):
    """Old-ledger monthly issuance, grouped at month end by employee number."""

    kind = "monthly-issuance"


class InterimVersion(ReportVersion):
    """New-ledger interim version as of a new issuance moment."""

    kind = "interim"

    def __init__(self, version_id, month, issued_at, entries, as_of: datetime):
        super().__init__(version_id, month, issued_at, entries)
        self.as_of = as_of


@dataclass(frozen=True)
class Bookmark:
    """A paginated bookmark bound to exactly one issued version."""

    version_id: str
    offset: int = 0

    def encode(self) -> str:
        raw = json.dumps({"v": self.version_id, "o": self.offset}, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @classmethod
    def decode(cls, token: str) -> "Bookmark":
        padding = "=" * (-len(token) % 4)
        data = json.loads(base64.urlsafe_b64decode(token + padding))
        return cls(version_id=data["v"], offset=int(data["o"]))


@dataclass(frozen=True)
class Page:
    version_id: str
    month: str
    offset: int
    entries: Tuple[IssuanceEntry, ...]
    denominator: int
    next_bookmark: Optional[Bookmark]


EntryInput = Union[IssuanceEntry, Tuple[str, str]]


class ReportService:
    def __init__(
        self,
        identities: Optional[IdentityRegistry] = None,
        facts: Optional[FactStore] = None,
    ) -> None:
        self.identities = identities or IdentityRegistry()
        self.facts = facts or FactStore()
        self._versions: Dict[str, ReportVersion] = {}
        self._issuance_by_month: Dict[str, MonthlyIssuance] = {}
        self._active: Dict[str, str] = {}
        self._seq = 0

    # -- issuance ---------------------------------------------------------

    def _next_version_id(self, prefix: str) -> str:
        self._seq += 1
        return "%s-%04d" % (prefix, self._seq)

    @staticmethod
    def _normalize(entries: Iterable[EntryInput]) -> List[IssuanceEntry]:
        seen: Dict[str, IssuanceEntry] = {}
        for item in entries:
            entry = item if isinstance(item, IssuanceEntry) else IssuanceEntry(employee_no=item[0], attribution=item[1])
            seen.setdefault(entry.employee_no, entry)
        return [seen[no] for no in sorted(seen)]

    def issue_monthly(
        self,
        month: str,
        entries: Iterable[EntryInput],
        issued_at: datetime,
    ) -> MonthlyIssuance:
        """Issue the immutable old-ledger monthly report for ``month``."""
        if month in self._issuance_by_month:
            raise ValueError("month %s was already issued" % month)
        normalized = self._normalize(entries)
        for entry in normalized:
            if not self.identities.knows_number(entry.employee_no):
                self.identities.register(entry.employee_no)
        version = MonthlyIssuance(
            version_id=self._next_version_id("issuance"),
            month=month,
            issued_at=issued_at,
            entries=normalized,
        )
        self._versions[version.version_id] = version
        self._issuance_by_month[month] = version
        self._active[month] = version.version_id
        return version

    def issue_interim(self, month: str, as_of: datetime) -> InterimVersion:
        """Interim version: attributions confirmed before ``as_of`` and
        effective for the same business date as the original issuance."""
        business_date = month_end(month)
        entries: List[IssuanceEntry] = []
        for stable_id in sorted(self.facts.stable_ids()):
            attribution = self.facts.attribution_at(stable_id, business_date, as_of)
            if attribution is None:
                continue
            entries.append(
                IssuanceEntry(
                    employee_no=self.identities.employee_no_for(stable_id),
                    attribution=attribution,
                )
            )
        entries.sort(key=lambda entry: entry.employee_no)
        version = InterimVersion(
            version_id=self._next_version_id("interim"),
            month=month,
            issued_at=as_of,
            entries=entries,
            as_of=as_of,
        )
        self._versions[version.version_id] = version
        return version

    # -- version lookup and activation -------------------------------------

    def get_version(self, version_id: str) -> ReportVersion:
        return self._versions[version_id]

    def issuance_for(self, month: str) -> MonthlyIssuance:
        return self._issuance_by_month[month]

    def active_version(self, month: str) -> ReportVersion:
        return self._versions[self._active[month]]

    def activate(self, version_id: str) -> None:
        version = self._versions[version_id]
        self._active[version.month] = version_id

    def activate_all(self, mapping: Dict[str, str]) -> None:
        """Atomically switch several months to new versions."""
        for month, version_id in mapping.items():
            if self._versions[version_id].month != month:
                raise ValueError("version %s is not for month %s" % (version_id, month))
        self._active.update(mapping)

    # -- bookmarks, pages, export -------------------------------------------

    def issue_bookmark(self, month: str) -> Bookmark:
        """Issue a paginated bookmark against the currently active version."""
        return Bookmark(version_id=self._active[month])

    def open_page(self, bookmark: Bookmark, page_size: int = 100) -> Page:
        """Open the page a bookmark points at, on its pinned version."""
        version = self._versions[bookmark.version_id]
        entries = version.entries[bookmark.offset : bookmark.offset + page_size]
        next_offset = bookmark.offset + page_size
        next_bookmark = Bookmark(version_id=version.version_id, offset=next_offset) if next_offset < len(version.entries) else None
        return Page(
            version_id=version.version_id,
            month=version.month,
            offset=bookmark.offset,
            entries=tuple(entries),
            denominator=version.denominator,
            next_bookmark=next_bookmark,
        )

    def export(self, bookmark: Bookmark) -> List[IssuanceEntry]:
        """Export the full roster of the bookmark's pinned version."""
        return list(self._versions[bookmark.version_id].entries)

    # -- diffing and pending materials ---------------------------------------

    def diff_count(self, month: str, as_of: datetime) -> int:
        """Stable employees whose attribution changed between the old monthly
        issuance and that day's interim version. Relabeling a number (07 shown
        as 17) resolves to the same stable identity and never counts; pending
        materials are not confirmed and never count."""
        issuance = self._issuance_by_month[month]
        business_date = issuance.business_date
        changed = 0
        seen: set = set()
        for entry in issuance.entries:
            stable_id = self.identities.stable_id_for(entry.employee_no)
            if stable_id in seen:
                continue
            seen.add(stable_id)
            new_attribution = self.facts.attribution_at(stable_id, business_date, as_of)
            if new_attribution is not None and new_attribution != entry.attribution:
                changed += 1
        return changed

    def pending_materials(self) -> List[PositionFact]:
        """Received-but-unsigned supplements, queryable independently."""
        return self.facts.pending()
