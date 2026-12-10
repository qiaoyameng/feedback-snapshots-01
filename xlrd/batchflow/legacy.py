"""Original single-page XLS intake path, preserved beside the batch pipeline.

Normal standalone work orders (an ordinary old ``.xls`` that is not a split
page required by a batch manifest) are opened with :func:`xlrd.open_workbook`
exactly like the classic import path and recorded in the legacy ledger with a
full row dump for later cross-checking.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from .model import (
    append_jsonl,
    atomic_write_json,
    new_id,
    sha256_file,
    utc_now_iso,
)


def dump_xls_text(path: str | Path, *, max_rows_per_sheet: int | None = None) -> str:
    """Produce a ``runxlrd.py show``-style textual dump of an old XLS file."""
    import xlrd

    buffer = io.StringIO()
    book = xlrd.open_workbook(str(path), logfile=io.StringIO())
    try:
        buffer.write("file: %s\n" % path)
        buffer.write("biff_version: %s\n" % getattr(book, "biff_version", "?"))
        for sheet in book.sheets():
            buffer.write("\n=== sheet: %r rows=%d cols=%d ===\n"
                         % (sheet.name, sheet.nrows, sheet.ncols))
            row_limit = sheet.nrows if max_rows_per_sheet is None else min(
                sheet.nrows, max_rows_per_sheet
            )
            for rowx in range(row_limit):
                values = []
                for colx in range(sheet.row_len(rowx)):
                    cell = sheet.cell(rowx, colx)
                    values.append("%s:%r" % (xlrd.cellname(rowx, colx), cell.value))
                buffer.write("row %d: %s\n" % (rowx + 1, " | ".join(values)))
    finally:
        book.release_resources()
    return buffer.getvalue()


class LegacyIntake:
    """Records and extracts ordinary single-page work orders."""

    def __init__(self, workdir: str | Path):
        self.workdir = Path(workdir)
        self.legacy_dir = self.workdir / "legacy"
        self.legacy_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.legacy_dir / "legacy_orders.jsonl"

    def receive_file(self, path: str | Path, *, reason: str = "unmatched-single-page",
                     extracted_rows: list[list[Any]] | None = None,
                     source_sha256: str | None = None) -> dict[str, Any]:
        source = Path(path)
        order_id = new_id("LEG")
        checksum = source_sha256 or sha256_file(source)
        dump = dump_xls_text(source)
        dump_path = self.legacy_dir / ("%s.txt" % order_id)
        dump_path.write_text(dump, encoding="utf-8")

        import xlrd

        book = xlrd.open_workbook(str(source), logfile=io.StringIO())
        try:
            sheet_names = list(book.sheet_names())
            sheets = []
            for sheet in book.sheets():
                rows = []
                for rowx in range(sheet.nrows):
                    rows.append([
                        sheet.cell(rowx, colx).value
                        for colx in range(sheet.row_len(rowx))
                    ])
                sheets.append({
                    "name": sheet.name,
                    "nrows": sheet.nrows,
                    "ncols": sheet.ncols,
                    "rows": rows,
                })
        finally:
            book.release_resources()

        record = {
            "order_id": order_id,
            "kind": "legacy-single-page-xls",
            "received_at": utc_now_iso(),
            "reason": reason,
            "source_name": source.name,
            "source_path": str(source.resolve()),
            "sha256": checksum,
            "size": source.stat().st_size,
            "sheet_names": sheet_names,
            "sheets": sheets,
            "dump_file": str(dump_path),
            "routed_via": "xlrd.open_workbook",
        }
        atomic_write_json(self.legacy_dir / ("%s.json" % order_id), record)
        append_jsonl(self.ledger_path, {
            "order_id": order_id,
            "received_at": record["received_at"],
            "source_name": source.name,
            "sha256": checksum,
            "reason": reason,
            "sheet_names": sheet_names,
        })
        return record

    def receive_page_data(self, page: Any, *, reason: str = "api-page-unmatched") -> dict[str, Any]:
        """Record a page supplied as parsed data (no backing XLS path)."""
        order_id = new_id("LEG")
        record = {
            "order_id": order_id,
            "kind": "legacy-single-page-data",
            "received_at": utc_now_iso(),
            "reason": reason,
            "source_name": page.source_name,
            "sha256": page.sha256,
            "size": page.size,
            "sheet_names": list(page.sheet_names),
            "sheets": [{
                "name": (page.sheet_names[0] if page.sheet_names else "ApiPage"),
                "nrows": page.nrows,
                "ncols": page.ncols,
                "rows": page.rows,
            }],
            "dump_file": None,
            "routed_via": "in-memory-page-data",
        }
        atomic_write_json(self.legacy_dir / ("%s.json" % order_id), record)
        append_jsonl(self.ledger_path, {
            "order_id": order_id,
            "received_at": record["received_at"],
            "source_name": page.source_name,
            "sha256": page.sha256,
            "reason": reason,
            "sheet_names": record["sheet_names"],
        })
        return record

    def ledger(self) -> list[dict[str, Any]]:
        from .model import read_jsonl

        return read_jsonl(self.ledger_path)
