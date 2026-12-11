"""Old archived CSV support: the fixed three-column contract.

The archive format is exactly::

    设备号,原量,原单位
    S1,10,摄氏

The module reads and writes those three columns and turns rows into
:class:`ArchiveRow` values that the ledger can reopen as original rows.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from .errors import ArchiveFormatError
from .units import normalize_number

ARCHIVE_COLUMNS: tuple[str, str, str] = ("设备号", "原量", "原单位")
ARCHIVE_HEADER = ",".join(ARCHIVE_COLUMNS)


@dataclass(frozen=True)
class ArchiveRow:
    """One row of the archived three-column CSV."""

    device_id: str
    raw_quantity: int | float
    raw_unit: str
    line_number: int = 0
    source_path: Optional[str] = None

    def triple(self) -> tuple[str, int | float, str]:
        return (self.device_id, self.raw_quantity, self.raw_unit)

    def as_csv_line(self) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow((self.device_id, self.raw_quantity, self.raw_unit))
        return buffer.getvalue().rstrip("\n")

    def to_dict(self) -> dict[str, Any]:
        return {
            "设备号": self.device_id,
            "原量": self.raw_quantity,
            "原单位": self.raw_unit,
            "line_number": self.line_number,
            "source_path": self.source_path,
        }


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("﻿") else text


def parse_archive_csv(
    content: str, *, source_path: Optional[str] = None, require_header: bool = True
) -> list[ArchiveRow]:
    """Parse CSV text into archive rows.

    Accepts the canonical Chinese header (with optional BOM / surrounding
    whitespace).  When ``require_header`` is false a headerless three-column
    body is also accepted.
    """

    if content is None or not str(content).strip():
        raise ArchiveFormatError("Archived CSV is empty")
    text = _strip_bom(str(content))
    reader = csv.reader(io.StringIO(text))
    records = [
        tuple(record) for record in reader if any(cell.strip() for cell in record)
    ]
    if not records:
        raise ArchiveFormatError("Archived CSV contains no rows")

    first = tuple(cell.strip() for cell in records[0])
    has_header = len(first) == 3 and (
        first[:3] == ARCHIVE_COLUMNS
        or (
            first[0] in {"设备号", "device_id", "device"}
            and first[1] in {"原量", "原数量", "quantity", "value"}
            and first[2] in {"原单位", "单位", "unit"}
        )
    )
    if has_header:
        if first[:3] != ARCHIVE_COLUMNS:
            raise ArchiveFormatError(
                f"Archive CSV header must be {ARCHIVE_HEADER!r}, got {first!r}"
            )
        data_records = records[1:]
        header_line = 1
    elif require_header:
        raise ArchiveFormatError(
            f"Archive CSV must start with header {ARCHIVE_HEADER!r}, got {first!r}"
        )
    else:
        data_records = records
        header_line = 0

    rows: list[ArchiveRow] = []
    for offset, record in enumerate(data_records, start=header_line + 1):
        if len(record) != 3:
            raise ArchiveFormatError(
                f"Archive CSV row {offset} must have exactly 3 columns, got {len(record)}: {record!r}"
            )
        device_id, raw_quantity_text, raw_unit = (cell.strip() for cell in record)
        if not device_id:
            raise ArchiveFormatError(f"Archive CSV row {offset} has empty 设备号")
        if not raw_unit:
            raise ArchiveFormatError(f"Archive CSV row {offset} has empty 原单位")
        try:
            raw_quantity = normalize_number(raw_quantity_text)
        except (ValueError, TypeError) as exc:
            raise ArchiveFormatError(
                f"Archive CSV row {offset} has invalid 原量 {raw_quantity_text!r}"
            ) from exc
        rows.append(
            ArchiveRow(
                device_id=device_id,
                raw_quantity=raw_quantity,
                raw_unit=raw_unit,
                line_number=offset,
                source_path=source_path,
            )
        )
    if not rows:
        raise ArchiveFormatError("Archived CSV has a header but no data rows")
    return rows


def read_archive_csv(path: str | Path) -> list[ArchiveRow]:
    """Read and parse an archived CSV file (UTF-8, BOM tolerant)."""

    file_path = Path(path)
    try:
        content = file_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ArchiveFormatError(f"Cannot read archive CSV {file_path}: {exc}") from exc
    return parse_archive_csv(content, source_path=str(file_path))


def render_archive_csv(rows: Iterable[ArchiveRow | tuple[Any, Any, Any]]) -> str:
    """Render archive rows as the canonical three-column CSV text."""

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(ARCHIVE_COLUMNS)
    for row in rows:
        if isinstance(row, ArchiveRow):
            writer.writerow((row.device_id, row.raw_quantity, row.raw_unit))
        else:
            if len(row) != 3:
                raise ArchiveFormatError(
                    "Archive rows must be (设备号, 原量, 原单位) triples"
                )
            device_id, quantity, unit = row
            writer.writerow((device_id, normalize_number(quantity), unit))
    return buffer.getvalue()


def write_archive_csv(
    rows: Iterable[ArchiveRow | tuple[Any, Any, Any]],
    path: str | Path,
    *,
    encoding: str = "utf-8",
) -> Path:
    """Write the canonical three-column CSV to ``path`` and return the path."""

    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(render_archive_csv(rows), encoding=encoding)
    return file_path
