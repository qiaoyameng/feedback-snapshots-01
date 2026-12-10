"""Minimal dependency-free ``.xlsx`` writer.

The migration runtime only depends on xlrd (for legacy ``.xls`` input).
Report artifacts are written as CSV plus a small valid SpreadsheetML workbook
using inline strings, so the reconciliation/export pages open in Excel and
are readable by ``openpyxl`` without adding a write dependency.
"""

from __future__ import annotations

import html
import zipfile
from pathlib import Path
from typing import Any, Sequence


def _xml_escape(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def _column_letter(column_index_1based: int) -> str:
    letters: list[str] = []
    value = column_index_1based
    while value > 0:
        value, remainder = divmod(value - 1, 26)
        letters.append(chr(ord("A") + remainder))
    return "".join(reversed(letters))


def _cell_xml(row_number: int, column_index: int, value: Any) -> str:
    reference = f"{_column_letter(column_index)}{row_number}"
    if value is None or value == "":
        return f'<c r="{reference}"/>'
    if isinstance(value, bool):
        return f'<c r="{reference}" t="b"><v>{1 if value else 0}</v></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{reference}"><v>{value}</v></c>'
    if isinstance(value, str):
        return (
            f'<c r="{reference}" t="inlineStr"><is>'
            f"<t xml:space=\"preserve\">{_xml_escape(value)}</t></is></c>"
        )
    return (
        f'<c r="{reference}" t="inlineStr"><is>'
        f"<t xml:space=\"preserve\">{_xml_escape(value)}</t></is></c>"
    )


def _sheet_xml(rows: Sequence[Sequence[Any]]) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        "<sheetData>",
    ]
    for row_index, row in enumerate(rows, start=1):
        parts.append(f'<row r="{row_index}">')
        for column_index, value in enumerate(row, start=1):
            parts.append(_cell_xml(row_index, column_index, value))
        parts.append("</row>")
    parts.append("</sheetData></worksheet>")
    return "".join(parts)


def write_xlsx(path: str | Path, sheets: dict[str, Sequence[Sequence[Any]]]) -> Path:
    """Write ``{sheet_name: rows}`` to a valid ``.xlsx`` file."""
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    sheet_names = list(sheets.keys())
    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    ]
    for index in range(1, len(sheet_names) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )

    workbook_sheets = []
    workbook_rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    ]
    for index, name in enumerate(sheet_names, start=1):
        escaped_name = _xml_escape(name[:31] or f"Sheet{index}")
        workbook_sheets.append(f'<sheet name="{escaped_name}" sheetId="{index}" r:id="rId{index}"/>')
        workbook_rels.append(
            f'<Relationship Id="rId{index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{index}.xml"/>'
        )
    workbook_rels.append("</Relationships>")

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{''.join(workbook_sheets)}</sheets></workbook>"
    )

    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "".join(content_types))
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", "".join(workbook_rels))
        for index, name in enumerate(sheet_names, start=1):
            archive.writestr(f"xl/worksheets/sheet{index}.xml", _sheet_xml(sheets[name]))

    return output_path
