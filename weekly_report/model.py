###############################################################################
#
# Weekly report model objects and value semantics.
#
# SPDX-License-Identifier: BSD-2-Clause
#
###############################################################################

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class WeeklyReportError(Exception):
    """Base exception for the weekly report package."""


class ValidationError(WeeklyReportError, ValueError):
    """A submission or query argument is invalid."""


class StoreClosedError(WeeklyReportError):
    """The report store has already been closed."""


class NoPublicationError(WeeklyReportError):
    """No published workbook exists for the requested week."""


class PublicationNotFoundError(WeeklyReportError):
    """The requested publication version doesn't exist or isn't ready."""


class WorkbookIntegrityError(WeeklyReportError):
    """A published workbook is missing or doesn't match its fingerprint."""


class PublicationInterrupted(WeeklyReportError):
    """A publication was deliberately interrupted at a fail point."""


class Action(str, Enum):
    """The action carried by an incoming qualification record."""

    SUBMIT = "submit"
    REVOKE = "revoke"
    RESTORE = "restore"


class IngestStatus(str, Enum):
    """The outcome of accepting an incoming record."""

    ACCEPTED = "accepted"
    IGNORED_OLDER = "ignored_older"
    IGNORED_UNAPPROVED = "ignored_unapproved"
    PAUSED = "paused"


class ResultStatus(str, Enum):
    """The value semantics of a daily or weekly aggregate.

    The four states are deliberately distinct:

    ``ok``
        A positive numerator over a positive denominator.
    ``true_zero``
        Records exist and the denominator is positive but the numerator is
        zero.  This is a real zero, not missing data.
    ``not_computable``
        Records exist but the denominator is zero, so no ratio is defined.
    ``no_data``
        No countable records exist at all.

    """

    OK = "ok"
    TRUE_ZERO = "true_zero"
    NOT_COMPUTABLE = "not_computable"
    NO_DATA = "no_data"


def classify(numerator: int, denominator: int, detail_count: int) -> ResultStatus:
    """Classify an aggregate without collapsing true zero into missing data."""

    if detail_count <= 0:
        return ResultStatus.NO_DATA
    if denominator <= 0:
        return ResultStatus.NOT_COMPUTABLE
    if numerator == 0:
        return ResultStatus.TRUE_ZERO
    return ResultStatus.OK


def _as_date(value: Any, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValidationError(
                f"{field_name} must be an ISO date (YYYY-MM-DD): {value!r}"
            ) from exc
    raise ValidationError(f"{field_name} must be a date or ISO date string")


def normalize_day(value: Any) -> date:
    """Convert a date-like value to a ``date``."""

    return _as_date(value, "day")


def week_key(value: Any) -> str:
    """Return the ISO week key for a date, for example ``2026-W50``."""

    day = _as_date(value, "week")
    iso_year, iso_week, _ = day.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def normalize_week(value: Any) -> str:
    """Normalize a date or ``YYYY-Www`` string to an ISO week key."""

    if isinstance(value, (date, datetime)):
        return week_key(value)
    if isinstance(value, str):
        text = value.strip().upper()
        if 7 <= len(text) <= 9 and text[4:6] == "-W":
            try:
                year = int(text[:4])
                week = int(text[6:])
            except ValueError as exc:
                raise ValidationError(f"Invalid ISO week: {value!r}") from exc
            if not 1 <= week <= 53:
                raise ValidationError(f"Invalid ISO week: {value!r}")
            try:
                # date.fromisocalendar() validates the year/week combination.
                date.fromisocalendar(year, week, 1)
            except ValueError as exc:
                raise ValidationError(f"Invalid ISO week: {value!r}") from exc
            return f"{year}-W{week:02d}"
    raise ValidationError(f"Invalid ISO week: {value!r}")


def week_bounds(week: str) -> tuple:
    """Return the Monday and Sunday for an ISO week key."""

    normalized = normalize_week(week)
    year = int(normalized[:4])
    number = int(normalized[6:])
    return (
        date.fromisocalendar(year, number, 1),
        date.fromisocalendar(year, number, 7),
    )


@dataclass
class Submission:
    """An incoming qualification record.

    ``document_id`` is the confirmed identity of the incoming document.  The
    qualification identity used for versioning is the tuple
    ``(document_id, ticket_no, valid_from, valid_to, service_date)``.  In
    particular, two tickets with the same number but different validity
    periods are *different* identities.

    ``revision`` is the sender's version.  A revision that isn't newer than
    the last accepted revision for the identity is ignored; a resend never
    rolls the ledger back.

    """

    document_id: str
    revision: int
    ticket_no: str
    valid_from: date
    valid_to: date
    service_date: date
    numerator: int
    denominator: int
    action: Action = Action.SUBMIT
    approved: bool = True

    @classmethod
    def from_mapping(cls, values: Dict[str, Any]) -> "Submission":
        """Build a submission from a JSON-like mapping."""

        if not isinstance(values, dict):
            raise ValidationError("Submission must be a mapping")
        try:
            return cls(
                document_id=values["document_id"],
                revision=values["revision"],
                ticket_no=values["ticket_no"],
                valid_from=values["valid_from"],
                valid_to=values["valid_to"],
                service_date=values["service_date"],
                numerator=values["numerator"],
                denominator=values["denominator"],
                action=values.get("action", Action.SUBMIT),
                approved=values.get("approved", True),
            )
        except KeyError as exc:
            raise ValidationError(f"Missing submission field: {exc.args[0]}") from exc

    def normalize(self) -> "Submission":
        """Validate and normalize a submission."""

        if not isinstance(self.document_id, str) or not self.document_id.strip():
            raise ValidationError("document_id must be a non-empty string")
        if not isinstance(self.ticket_no, str) or not self.ticket_no.strip():
            raise ValidationError("ticket_no must be a non-empty string")
        if not isinstance(self.revision, int) or isinstance(self.revision, bool):
            raise ValidationError("revision must be a positive integer")
        if self.revision < 1:
            raise ValidationError("revision must be a positive integer")
        for name, value in (
            ("numerator", self.numerator),
            ("denominator", self.denominator),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValidationError(f"{name} must be a non-negative integer")
        if self.numerator > self.denominator:
            raise ValidationError("numerator can't exceed denominator")

        try:
            action = Action(self.action)
        except ValueError as exc:
            raise ValidationError(f"Unknown action: {self.action!r}") from exc

        valid_from = _as_date(self.valid_from, "valid_from")
        valid_to = _as_date(self.valid_to, "valid_to")
        service_date = _as_date(self.service_date, "service_date")
        if valid_from > valid_to:
            raise ValidationError("valid_from can't be after valid_to")
        if not valid_from <= service_date <= valid_to:
            raise ValidationError("service_date must fall within the validity period")

        return Submission(
            document_id=self.document_id.strip(),
            revision=self.revision,
            ticket_no=self.ticket_no.strip(),
            valid_from=valid_from,
            valid_to=valid_to,
            service_date=service_date,
            numerator=self.numerator,
            denominator=self.denominator,
            action=action,
            approved=bool(self.approved),
        )


@dataclass(frozen=True)
class IngestResult:
    """The per-record outcome of an ingest call."""

    status: IngestStatus
    reason: str = ""
    revision: Optional[int] = None


@dataclass(frozen=True)
class DailyResult:
    """An immutable daily aggregate for one publication version."""

    version: int
    day: date
    week: str
    status: ResultStatus
    numerator: int
    denominator: int
    detail_count: int
    sealed: bool = False
    sealed_version: Optional[int] = None

    @property
    def ratio(self) -> Optional[float]:
        if self.status in (ResultStatus.NO_DATA, ResultStatus.NOT_COMPUTABLE):
            return None
        return self.numerator / self.denominator

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "day": self.day.isoformat(),
            "week": self.week,
            "status": self.status.value,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "ratio": self.ratio,
            "detail_count": self.detail_count,
            "sealed": self.sealed,
            "sealed_version": self.sealed_version,
        }


@dataclass(frozen=True)
class WeeklyResult:
    """An immutable weekly aggregate.  Its daily values share its version."""

    version: int
    week: str
    status: ResultStatus
    numerator: int
    denominator: int
    detail_count: int
    days: List[DailyResult] = field(default_factory=list)
    sealed_day_count: int = 0

    @property
    def ratio(self) -> Optional[float]:
        if self.status in (ResultStatus.NO_DATA, ResultStatus.NOT_COMPUTABLE):
            return None
        return self.numerator / self.denominator

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "week": self.week,
            "status": self.status.value,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "ratio": self.ratio,
            "detail_count": self.detail_count,
            "sealed_day_count": self.sealed_day_count,
            "days": [item.as_dict() for item in self.days],
        }


@dataclass(frozen=True)
class DetailRecord:
    """One active qualification in a publication's detail snapshot."""

    version: int
    event_seq: int
    day: date
    week: str
    document_id: str
    ticket_no: str
    valid_from: date
    valid_to: date
    revision: int
    action: Action
    numerator: int
    denominator: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "event_seq": self.event_seq,
            "day": self.day.isoformat(),
            "week": self.week,
            "document_id": self.document_id,
            "ticket_no": self.ticket_no,
            "valid_from": self.valid_from.isoformat(),
            "valid_to": self.valid_to.isoformat(),
            "revision": self.revision,
            "action": self.action.value,
            "numerator": self.numerator,
            "denominator": self.denominator,
        }


@dataclass(frozen=True)
class Publication:
    """A versioned workbook publication.

    ``ledger_seq`` is the append-only ledger high-water mark from which the
    publication was built.  All of the publication's daily rows, weekly row,
    detail rows, and the workbook are derived from that same snapshot.

    """

    version: int
    week: str
    status: str
    path: str
    sha256: str
    size_bytes: int
    ledger_seq: int
    created_at: str
    ready_at: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "week": self.week,
            "status": self.status,
            "path": self.path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "ledger_seq": self.ledger_seq,
            "created_at": self.created_at,
            "ready_at": self.ready_at,
        }


@dataclass(frozen=True)
class SealedDay:
    """The frozen metadata for a formally sealed day."""

    day: date
    week: str
    version: int
    status: ResultStatus
    numerator: int
    denominator: int
    detail_count: int
    sealed_at: str
