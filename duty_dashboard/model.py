"""Keyed domain model for the duty dashboard.

The dashboard is built around immutable primary keys rather than display
names or sheet positions:

* ``station_id``  - stable identity of a pumping station (display names may
  repeat, e.g. two stations both called ``A``).
* ``ticket_id``   - primary key of one issued original ticket (one 原票).
* ``report_id``   - stable identity of a reported item across corrections.
  A late correction moves the item to another day / changes its value and
  creates a new ticket version that points back via ``correction_of``.
* ``dedupe_key``  - identity of one physical submission. Two rows carrying
  the same key are the same ticket re-submitted (同份重投) and must be
  counted once; different ``source_id`` / ``dedupe_key`` rows are genuinely
  independent incoming items (两泵独立来件) and must be summed.
* ``batch_id``    - replaceable provenance for a source batch. Replacing a
  batch never changes ticket primary keys.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional

WEEKDAYS_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

ROUND_MORNING = "morning"
ROUND_SHIFT_END = "shift_end"

ROUND_LABELS = {
    ROUND_MORNING: "上午",
    ROUND_SHIFT_END: "收班",
}

SCOPE_ALL = "ALL"
SCOPE_MORNING = "MORNING"
SCOPE_END = "END"
SCOPE_STATION = "STATION"

SCOPE_LABELS = {
    SCOPE_ALL: "上午+收班合计",
    SCOPE_MORNING: "上午",
    SCOPE_END: "收班",
    SCOPE_STATION: "本站全部原票",
}

TUE = "2026-12-08"
WED = "2026-12-09"
MON = "2026-12-07"


def weekday_cn(iso_date: str) -> str:
    year, month, day = (int(part) for part in iso_date.split("-"))
    return WEEKDAYS_CN[date(year, month, day).weekday()]


def short_date_label(iso_date: str, compare: bool = False) -> str:
    """Compact axis label such as ``12-08 周二``."""
    _, month, day = iso_date.split("-")
    label = f"{int(month):02d}-{int(day):02d} {weekday_cn(iso_date)}"
    if compare:
        label += "·对照"
    return label


def full_date_label(iso_date: str, compare: bool = False) -> str:
    label = f"{iso_date} {weekday_cn(iso_date)}"
    if compare:
        label += "（对照日期）"
    return label


def evidence_key(issuance_id: str, station_id: str, business_date: Optional[str],
                 scope: str) -> str:
    """Stable locator key embedded in every evidence block.

    ``business_date`` is ``None`` for the per-station block.
    """
    date_part = business_date or "STATION"
    return f"EV|{issuance_id}|{station_id}|{date_part}|{scope}"


def parse_evidence_key(key: str) -> dict:
    parts = key.split("|")
    if len(parts) != 5 or parts[0] != "EV":
        raise ValueError(f"not an evidence key: {key!r}")
    _, issuance_id, station_id, date_part, scope = parts
    return {
        "issuance_id": issuance_id,
        "station_id": station_id,
        "business_date": None if date_part == "STATION" else date_part,
        "scope": scope,
    }


def defined_name_token(station_id: str) -> str:
    """Convert a station id into a valid Excel defined-name token."""
    token = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in station_id)
    if token[0].isdigit():
        token = "STN_" + token
    return f"STN_{token}"


def format_quantity(value: Optional[float]) -> str:
    if value is None:
        return ""
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


@dataclass(frozen=True)
class Region:
    region_id: str
    name: str
    # Schematic map panel rectangle in zero-based worksheet coordinates.
    panel_row1: int
    panel_col1: int
    panel_row2: int
    panel_col2: int
    color: str
    title_color: str = "#1F3864"


@dataclass(frozen=True)
class Station:
    station_id: str
    name: str
    region_id: str
    map_row: int
    map_col: int


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    report_id: str
    version: int
    correction_of: Optional[str]
    status: str  # "issued" or "superseded"
    station_id: str
    batch_id: str
    source_id: str
    source_name: str
    round: str
    business_date: str
    quantity: float
    dedupe_key: str
    received_at: str
    introduced_in: str


@dataclass(frozen=True)
class Issuance:
    issuance_id: str
    label: str
    issued_at: str
    note: str


@dataclass(frozen=True)
class LayoutProfile:
    """Presentation layout for a workbook build.

    The builder is fully driven by keys; inserting an extra comparison date
    column or reordering stations only changes these lists, never the
    primary-key resolution of links and chart ranges.
    """

    layout_id: str
    date_axis: list[str]
    compare_dates: frozenset[str]
    station_order: Optional[list[str]] = None
    show_round_blocks: bool = True
    chart_type: str = "line"

    def is_compare(self, iso_date: str) -> bool:
        return iso_date in self.compare_dates
