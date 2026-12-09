"""Dataclasses describing a parsed supplier XLS report and its audit facts."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from .model import TxnLike


@dataclass(frozen=True)
class Coord:
    """1-based human-facing coordinate of a cell inside an original workbook."""

    sheet: str
    row: int
    col: int

    def label(self) -> str:
        return f"{self.sheet}!R{self.row}C{self.col}"


@dataclass
class RowFact:
    """One physical row of a sheet, preserved for item-by-item reconciliation."""

    sheet: str
    row_index: int  # 0-based xlrd row
    values: dict[int, Any] = field(default_factory=dict)  # 0-based col -> value
    ctypes: dict[int, int] = field(default_factory=dict)
    kind: str = "other"  # header|metadata|record|tail_total|segment|blank|other
    text: str = ""
    note: str = ""

    @property
    def row_number(self) -> int:
        return self.row_index + 1

    def coord(self, col_index: int) -> Coord:
        return Coord(self.sheet, self.row_number, col_index + 1)

    def nonempty_cells(self) -> list[tuple[int, Any]]:
        return [(col, value) for col, value in sorted(self.values.items()) if value not in (None, "")]


@dataclass
class TailTotal:
    sheet: str
    row_index: int
    label: str
    label_coord: Coord
    totals: list[dict[str, Any]] = field(default_factory=list)
    lookalikes: list[TxnLike] = field(default_factory=list)
    lookalike_cells: list[dict[str, Any]] = field(default_factory=list)

    @property
    def row_number(self) -> int:
        return self.row_index + 1


@dataclass
class CoverageSegment:
    index: int
    sheet: str
    marker_row: int | None  # 1-based
    page_no: int | None
    page_count: int | None
    declared_days: list[dt.date] = field(default_factory=list)
    start_row: int | None = None
    end_row: int | None = None
    raw_text: str = ""


@dataclass
class CoverageProof:
    signed: bool = False
    signer: str | None = None
    signature_token: str | None = None
    digest_marker: str | None = None
    digest_verified: bool | None = None
    declared_days: list[dt.date] = field(default_factory=list)
    segments: list[CoverageSegment] = field(default_factory=list)
    declared_page_count: int | None = None
    segment_count: int = 0
    first_page_blank: bool = False
    boundary_complete: bool = False
    has_coverage_dates: bool = False
    complete: bool = False
    reasons: list[str] = field(default_factory=list)


@dataclass
class Record:
    supplier: str
    service_day: dt.date | None
    region: str | None
    record_id: str
    fields: dict[str, Any] = field(default_factory=dict)
    source_file: str = ""
    source_sheet: str = ""
    source_row: int = 0  # 1-based
    id_col: int = 0  # 1-based column of the id cell
    coord: Coord | None = None
    segment_index: int | None = None

    def canonical_fields(self) -> dict[str, str]:
        """Comparable string form of every mapped field (numbers normalised)."""
        result: dict[str, str] = {}
        for key, value in self.fields.items():
            if value is None or value == "":
                continue
            if isinstance(value, float) and value.is_integer():
                result[key] = str(int(value))
            else:
                result[key] = str(value).strip()
        return result


@dataclass
class ParsedReport:
    path: str
    file_name: str
    sha256: str
    supplier: str | None = None
    region: str | None = None
    edition: str | None = None
    batch_id: str | None = None
    report_kind: str = "unknown"  # full|detail|unknown
    parent_edition: str | None = None
    received_at: str | None = None
    meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    header_row: int | None = None  # 1-based
    header_sheet: str | None = None
    column_map: dict[str, int] = field(default_factory=dict)  # field -> 0-based col
    rows: list[RowFact] = field(default_factory=list)
    records: list[Record] = field(default_factory=list)
    tail_totals: list[TailTotal] = field(default_factory=list)
    coverage: CoverageProof = field(default_factory=CoverageProof)
    warnings: list[str] = field(default_factory=list)
    parse_ok: bool = True
    parse_error: str | None = None
