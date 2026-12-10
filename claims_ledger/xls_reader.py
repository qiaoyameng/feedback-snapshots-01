"""Read old ``.xls`` source workbooks through ``xlrd``.

The reader returns a small neutral grid model so the mapping/allocation code
does not depend on xlrd internals.  ``.xlsx`` files are supported when
``openpyxl`` is available (the migration target is legacy XLS, so xlrd is
the primary path).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


def column_letter(column_index_1based: int) -> str:
    """Convert a 1-based column number to an Excel letter (1 -> A, 27 -> AA)."""
    letters: list[str] = []
    value = column_index_1based
    while value > 0:
        value, remainder = divmod(value - 1, 26)
        letters.append(chr(ord("A") + remainder))
    return "".join(reversed(letters))


def coordinate(row_1based: int, column_1based: int) -> str:
    return f"{column_letter(column_1based)}{row_1based}"


@dataclass(frozen=True)
class Cell:
    coordinate: str
    row: int
    column: int
    value: Any
    cell_type: int = 0

    @property
    def is_empty(self) -> bool:
        return self.value is None or self.value == ""


@dataclass
class SheetGrid:
    name: str
    rows: list[list[Cell]] = field(default_factory=list)

    @property
    def nrows(self) -> int:
        return len(self.rows)

    @property
    def ncols(self) -> int:
        return max((len(row) for row in self.rows), default=0)

    def cell(self, row_1based: int, column_1based: int) -> Optional[Cell]:
        row_index = row_1based - 1
        column_index = column_1based - 1
        if row_index < 0 or row_index >= len(self.rows):
            return None
        row = self.rows[row_index]
        if column_index < 0 or column_index >= len(row):
            return None
        return row[column_index]

    def raw_rows(self) -> list[list[Any]]:
        return [[cell.value for cell in row] for row in self.rows]


@dataclass
class WorkbookGrid:
    path: Path
    sheets: list[SheetGrid]

    @property
    def file_name(self) -> str:
        return self.path.name

    def sheet_names(self) -> list[str]:
        return [sheet.name for sheet in self.sheets]

    def sheet(self, name: str) -> SheetGrid:
        for sheet in self.sheets:
            if sheet.name == name:
                return sheet
        raise KeyError(f"worksheet {name!r} not found in {self.file_name}")


def _read_xls(path: Path) -> WorkbookGrid:
    import xlrd

    workbook = xlrd.open_workbook(str(path), formatting_info=False)
    sheets: list[SheetGrid] = []
    for sheet_index in range(workbook.nsheets):
        sheet = workbook.sheet_by_index(sheet_index)
        grid_rows: list[list[Cell]] = []
        for row_index in range(sheet.nrows):
            grid_row: list[Cell] = []
            for column_index in range(sheet.ncols):
                cell = sheet.cell(row_index, column_index)
                row_1based = row_index + 1
                column_1based = column_index + 1
                value: Any = cell.value
                if cell.ctype == xlrd.XL_CELL_EMPTY or cell.ctype == xlrd.XL_CELL_BLANK:
                    value = None
                elif cell.ctype == xlrd.XL_CELL_TEXT:
                    value = value.strip() if isinstance(value, str) else value
                grid_row.append(
                    Cell(
                        coordinate=coordinate(row_1based, column_1based),
                        row=row_1based,
                        column=column_1based,
                        value=value,
                        cell_type=cell.ctype,
                    )
                )
            grid_rows.append(grid_row)
        sheets.append(SheetGrid(name=sheet.name, rows=grid_rows))
    return WorkbookGrid(path=path, sheets=sheets)


def _read_xlsx(path: Path) -> WorkbookGrid:
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - optional adapter
        raise RuntimeError("reading .xlsx requires openpyxl") from exc

    workbook = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    sheets: list[SheetGrid] = []
    for worksheet in workbook.worksheets:
        grid_rows: list[list[Cell]] = []
        for row_index, raw_row in enumerate(
            worksheet.iter_rows(values_only=True), start=1
        ):
            grid_row: list[Cell] = []
            for column_index, value in enumerate(raw_row, start=1):
                if isinstance(value, str):
                    value = value.strip()
                grid_row.append(
                    Cell(
                        coordinate=coordinate(row_index, column_index),
                        row=row_index,
                        column=column_index,
                        value=value if value is not None else None,
                    )
                )
            grid_rows.append(grid_row)
        sheets.append(SheetGrid(name=worksheet.title, rows=grid_rows))
    workbook.close()
    return WorkbookGrid(path=path, sheets=sheets)


def read_workbook(path: str | Path) -> WorkbookGrid:
    """Read an ``.xls`` (or optionally ``.xlsx``) workbook into a grid."""
    workbook_path = Path(path)
    suffix = workbook_path.suffix.lower()
    if suffix == ".xls":
        return _read_xls(workbook_path)
    if suffix in (".xlsx", ".xlsm"):
        return _read_xlsx(workbook_path)
    raise ValueError(f"unsupported spreadsheet format: {workbook_path.suffix}")
