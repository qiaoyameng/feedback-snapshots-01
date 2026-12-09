"""Domain models for the settlement layout migration."""

from dataclasses import dataclass, field
from enum import Enum


class LayoutVersion(str, Enum):
    """Actual layout rule a source section was confirmed under."""

    LEGACY_MERGED_TITLE = "v1-legacy-merged-title"
    TWO_COLUMN = "v2-two-column"
    MIXED_TRANSITION = "v1v2-mixed-transition"


class EventType(str, Enum):
    SIGN_DEFAULT = "sign_default"
    SIGN_UNIT = "sign_unit"
    REVOKE_DEFAULT = "revoke_default"
    RESIGN_UNIT = "resign_unit"


class ResolutionBasis(str, Enum):
    SIGNED_DEFAULT = "signed_default"
    EXPLICIT_SIGN = "explicit_sign"
    VALID_RESIGN = "valid_resign"
    ROW_UNIT = "row_unit"
    MISSING = "missing"


@dataclass(frozen=True)
class SourceRef:
    """Physical location of a row in the incoming documents."""

    doc_id: str
    sheet_name: str
    rowx: int

    @property
    def txn_id(self):
        return f"{self.doc_id}!{self.sheet_name}!r{self.rowx}"


@dataclass(frozen=True)
class RowRange:
    """Half-open original row range covered by a section or instruction."""

    row_lo: int
    row_hi: int

    def contains(self, rowx):
        return self.row_lo <= rowx < self.row_hi

    def as_text(self):
        return f"rows[{self.row_lo}:{self.row_hi}]"


@dataclass
class GroupSection:
    """One crew section on one page, with its physical boundaries."""

    group_code: str
    group_name: str
    doc_id: str
    sheet_name: str
    page_label: str
    layout_version: LayoutVersion
    row_lo: int
    row_hi: int
    subtotal_rowx: int | None = None
    boundary_note: str = ""

    @property
    def range(self):
        return RowRange(self.row_lo, self.row_hi)


@dataclass
class RawTransaction:
    """A trade row as observed in an incoming document."""

    source: SourceRef
    trade_no: str
    group_code: str | None
    group_name: str | None
    quantity: float | None
    raw_unit: str | None
    amount: float | None
    covered_original_range: RowRange
    confirmation_version: LayoutVersion
    attribution_ok: bool = True
    quarantine_reason: str = ""


@dataclass
class SigningEvent:
    """A signed instruction from the signing ledger.

    ``event_id`` is the ledger's natural key: repeated sends (including
    correction re-sends) carry the same id and must never be applied twice.
    """

    event_id: str
    seq: int
    event_type: EventType
    group_code: str
    covered_range: RowRange
    txn_ref: str | None = None
    unit: str | None = None
    doc_id: str = ""
    sheet_name: str = ""


@dataclass
class FactTransaction:
    """A migrated fact row: only attributable trades reach this table."""

    txn_id: str
    trade_no: str
    group_code: str
    group_name: str
    effective_unit: str | None
    quantity: float | None
    amount: float | None
    source_doc: str
    source_sheet: str
    source_rowx: int
    covered_original_range: str
    confirmation_version: str
    resolution_basis: str


@dataclass
class QuarantinedRow:
    txn_id: str
    reason: str
    source_doc: str
    source_sheet: str
    source_rowx: int
    raw_payload: str


@dataclass
class PageSubtotal:
    doc_id: str
    sheet_name: str
    page_label: str
    group_code: str
    group_name: str
    subtotal_rowx: int | None
    section_row_lo: int
    section_row_hi: int
    boundary_with: str
    layout_version: str
