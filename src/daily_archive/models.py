"""Domain model for polymorphic daily-report intake.

The archive keeps two different ideas apart:

* ``raw`` is the JSON scalar exactly as it arrived (``2`` stays an int,
  ``"02"`` stays a string, a missing code stays ``None``).
* ``display`` is the code rendered for humans (``"02"`` keeps its leading
  zero), while ``sort_key`` is the value actually used for ordering.

Only :class:`SourceIdentity` is allowed to travel between requests.  Page
cursors deliberately do not use positions, offsets or display codes, because
all of those can shift or become ambiguous when a report changes.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Literal

Region = Literal["numeric", "text"]
CategoryStatus = Literal["confirmed", "pending"]


class ArchiveError(Exception):
    """Base class for archive failures."""


class InvalidReportError(ArchiveError):
    """The incoming report cannot be archived."""


class InvalidCursorError(ArchiveError):
    """A continuation cursor is malformed or belongs to another report."""


class AmbiguousCodeError(ArchiveError):
    """A display code identifies more than one item.

    Display codes are not identities: the same rendered digits may appear in
    the numeric and the text region, or twice with different source values.
    Callers must pick a concrete ``item_id`` and use that as the cursor.
    """

    def __init__(self, code: str, item_ids: tuple[str, ...]) -> None:
        self.code = code
        self.item_ids = item_ids
        super().__init__(
            f"display code {code!r} matches {len(item_ids)} items: "
            + ", ".join(item_ids)
        )


class SortRegion(Enum):
    """Region precedence: numeric items come first, then text items."""

    NUMERIC = (0, "numeric")
    UNCONFIRMED = (1, "unconfirmed")
    TEXT = (2, "text")

    @property
    def partition(self) -> int:
        return self.value[0]

    @property
    def label(self) -> str:
        return self.value[1]

    @property
    def is_sorted(self) -> bool:
        return self is not SortRegion.UNCONFIRMED


class CodeKind(Enum):
    """JSON scalar type of a source code."""

    NUMBER = "number"
    STRING = "string"
    NULL = "null"

    @property
    def is_sortable(self) -> bool:
        return self is not CodeKind.NULL


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    """Stable locator of one archived item.

    The report id plus the item id is the only addressing scheme that stays
    valid across re-archiving, duplicate display codes and region boundaries.
    """

    report_id: str
    item_id: str

    def encode(self) -> str:
        payload = json.dumps(
            {"report_id": self.report_id, "item_id": self.item_id},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, token: str) -> SourceIdentity:
        try:
            padding = "=" * (-len(token) % 4)
            payload = base64.urlsafe_b64decode(token + padding)
            data = json.loads(payload)
            report_id = data["report_id"]
            item_id = data["item_id"]
        except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise InvalidCursorError(f"invalid cursor: {token!r}") from exc
        if not isinstance(report_id, str) or not isinstance(item_id, str):
            raise InvalidCursorError(f"invalid cursor: {token!r}")
        return cls(report_id=report_id, item_id=item_id)


@dataclass(frozen=True, slots=True)
class PageRequest:
    """A page read anchored on a concrete item.

    ``Serializable`` meaning: pass the same identity back and you get the
    same logical position, no matter how many items share its display code.
    """

    limit: int = 2
    after: SourceIdentity | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= 100:
            raise ValueError("limit must be between 1 and 100")


@dataclass(frozen=True, slots=True)
class ArchiveItem:
    """One archived report item as returned by the read side."""

    report_id: str
    item_id: str
    category: str
    category_status: CategoryStatus
    source_category: str | None
    region: str
    raw: Any
    raw_type: CodeKind
    display: str
    sort_key: int | str | None
    missing: bool
    partition: int | None

    @property
    def is_sorted(self) -> bool:
        return self.partition is not None

    @property
    def needs_review(self) -> bool:
        return self.category_status == "pending"

    @property
    def item_no(self) -> str:
        """The original item number, usable as a stable locator."""
        return self.item_id

    @property
    def original_code(self) -> Any:
        """The code exactly as it arrived, preserving its JSON type."""
        return self.raw

    @property
    def display_code(self) -> str:
        """The code rendered for humans/legacy readers."""
        return self.display

    def to_dict(self) -> dict[str, Any]:
        """Return the wire representation used by details and pages."""
        return {
            "report_id": self.report_id,
            "item_id": self.item_id,
            "item_no": self.item_id,
            "category": self.category,
            "category_status": self.category_status,
            "source_category": self.source_category,
            "region": self.region,
            "raw": self.raw,
            "original_code": self.raw,
            "raw_type": self.raw_type.value,
            "display": self.display,
            "display_code": self.display,
            "missing": self.missing,
            "sort_key": self.sort_key,
            "partition": self.partition,
        }


@dataclass(frozen=True, slots=True)
class Page:
    """A stable slice of a report, plus everything needed to continue.

    ``previous`` and ``next`` are the items immediately adjacent to the
    anchor.  On a page without an anchor (the first page) ``next`` points at
    the first item of the page.  ``continuation`` is the identity to pass as
    ``after`` for the next page, which is the last item of ``items`` when
    more remain.
    """

    report_id: str
    items: tuple[ArchiveItem, ...]
    before: tuple[ArchiveItem, ...]
    after: tuple[ArchiveItem, ...]
    anchor: SourceIdentity | None = None
    previous: SourceIdentity | None = None
    next: SourceIdentity | None = None
    continuation: SourceIdentity | None = None
    has_previous: bool = False
    has_next: bool = False
    total: int = 0
    region: str | None = None
    cursor_region: str | None = None
    read_stats: ReadStats = field(default_factory=lambda: ReadStats.empty())

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "items": [item.to_dict() for item in self.items],
            "before": [item.to_dict() for item in self.before],
            "after": [item.to_dict() for item in self.after],
            "anchor": self.anchor.encode() if self.anchor else None,
            "previous": self.previous.encode() if self.previous else None,
            "next": self.next.encode() if self.next else None,
            "continuation": self.continuation.encode()
            if self.continuation
            else None,
            "has_previous": self.has_previous,
            "has_next": self.has_next,
            "total": self.total,
            "region": self.region,
            "cursor_region": self.cursor_region,
            "read_stats": self.read_stats.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ReadStats:
    """Observable read volume for one archive query."""

    vm_steps: int = 0
    source_rows: int = 0
    anchor_item_id: str | None = None
    cursor_region: str | None = None

    @classmethod
    def empty(cls) -> ReadStats:
        return cls()

    def to_dict(self) -> dict[str, Any]:
        return {
            "vm_steps": self.vm_steps,
            "source_rows": self.source_rows,
            "anchor_item_id": self.anchor_item_id,
            "cursor_region": self.cursor_region,
        }


def classify_region(category: str, raw: Any) -> tuple[str, CategoryStatus]:
    """Map a source category and value to a region.

    Categories named ``numeric``/``number`` and ``text``/``string`` are
    authoritative.  Anything else is taken at face value when possible and
    otherwise parked as ``pending`` so it never silently lands in a region.
    """
    lowered = category.strip().lower()
    if lowered in {"numeric", "number", "int", "integer", "float", "decimal"}:
        return "numeric", "confirmed"
    if lowered in {"text", "string", "str"}:
        return "text", "confirmed"
    if lowered in {"unknown", "unconfirmed", "pending"}:
        return "unconfirmed", "pending"
    if isinstance(raw, (int, float, Decimal)) and not isinstance(raw, bool):
        return "numeric", "pending"
    if isinstance(raw, str):
        return "text", "pending"
    return "unconfirmed", "pending"


def classify_raw(value: Any) -> CodeKind:
    if value is None:
        return CodeKind.NULL
    if isinstance(value, str):
        return CodeKind.STRING
    if isinstance(value, bool):
        raise InvalidReportError("booleans are not valid codes")
    if isinstance(value, int):
        return CodeKind.NUMBER
    if isinstance(value, float):
        if value != value or value in {float("inf"), float("-inf")}:
            raise InvalidReportError("non-finite numbers are not valid codes")
        return CodeKind.NUMBER
    if isinstance(value, Decimal):
        return CodeKind.NUMBER
    raise InvalidReportError(
        f"code must be a JSON number, string or null, got {type(value).__name__}"
    )


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise InvalidReportError("booleans are not numeric codes")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:
            raise InvalidReportError(
                f"{value!r} is not a numeric code"
            ) from exc
    raise InvalidReportError(f"{value!r} is not a numeric code")


def _normalize_number(value: Any) -> int | float:
    decimal = _to_decimal(value)
    if decimal == decimal.to_integral_value():
        return int(decimal)
    return float(decimal)


def display_of(value: Any) -> str:
    """Render a stored scalar without changing its textual form."""
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(_normalize_number(value))
    return str(value)


def build_item(
    *, report_id: str, item_id: str, category: str, raw: Any
) -> ArchiveItem:
    """Validate an incoming item and prepare its stored/displayed shape."""
    if not item_id:
        raise InvalidReportError("item_id must not be empty")
    raw_kind = classify_raw(raw)
    region, status = classify_region(category, raw)

    if region == "numeric" and raw is None:
        sort_key: int | str | None = None
        missing = True
    elif region == "numeric":
        sort_key = _normalize_number(raw)
        missing = False
    elif region == "text" and raw is None:
        sort_key = None
        missing = True
    elif region == "text":
        if raw_kind is CodeKind.NULL:
            raise InvalidReportError(f"text item {item_id!r} has no code")
        sort_key = display_of(raw)
        missing = False
    else:
        sort_key = None
        missing = raw is None

    if raw is None:
        display = ""
    else:
        display = display_of(raw)

    return ArchiveItem(
        report_id=report_id,
        item_id=item_id,
        category=category,
        category_status=status,
        source_category=category,
        region=region,
        raw=raw,
        raw_type=raw_kind,
        display=display,
        sort_key=sort_key,
        missing=missing,
        partition=SortRegion.NUMERIC.partition
        if region == "numeric"
        else SortRegion.TEXT.partition
        if region == "text"
        else None,
    )


def coerce_item(
    *, report_id: str, item_id: str, category: str | None, raw: Any
) -> ArchiveItem:
    """Like :func:`build_item`, but parks items without a usable category.

    An unconfirmed category is not enough to pick a sort region, even when the
    scalar type looks numeric or textual.  Such items stay addressable by
    item id but never enter the browsing order.
    """
    if category is None or not category.strip():
        category = "unconfirmed"
    lowered = category.strip().lower()
    if lowered in {"unknown", "unconfirmed", "pending"}:
        category = "unconfirmed"
    return build_item(
        report_id=report_id, item_id=item_id, category=category, raw=raw
    )


__all__ = [
    "AmbiguousCodeError",
    "ArchiveError",
    "ArchiveItem",
    "CategoryStatus",
    "CodeKind",
    "InvalidCursorError",
    "InvalidReportError",
    "Page",
    "PageRequest",
    "ReadStats",
    "Region",
    "SortRegion",
    "SourceIdentity",
    "build_item",
    "classify_raw",
    "classify_region",
    "coerce_item",
]
