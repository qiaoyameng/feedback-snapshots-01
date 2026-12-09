"""Apply accepted errata to produce a new workbook version.

The version ledger never mutates the source workbook.  It writes a sibling
``.xls`` and a JSON manifest showing exactly which cells moved, why, and which
original-document cells were left alone.

Rules:

* an adopted in-place correction changes the cell value;
* an adopted move correction changes the value at the *current* cell;
* an adopted pair is applied only when every side is safe; otherwise neither
  side changes;
* ordinary uncorrected cells are untouched and remain queryable by the
  ``origins`` lookup.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .engine import Reconciler
from .model import Layout, Page, col_to_index, money_text, normalize_cell


class VersionError(RuntimeError):
    pass


def _import_xlwt():
    try:
        import xlwt  # type: ignore
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise VersionError(
            "writing a new .xls needs the xlwt package (pip install xlwt)"
        ) from exc
    return xlwt


_HEADERS = {
    "txn": "TXN",
    "date": "DATE",
    "description": "DESCRIPTION",
    "amount": "AMOUNT",
    "side": "SIDE",
    "document": "DOCUMENT",
}


def _header_row(layout: Layout) -> List[Any]:
    width = max(col_to_index(getattr(layout, name)) for name in _HEADERS) + 1
    values = [""] * width
    for name, title in _HEADERS.items():
        values[col_to_index(getattr(layout, name))] = title
    return values


def _row_values(page: Page, row: Any, amount_override: Optional[str]) -> List[Any]:
    width = max(col_to_index(getattr(page.layout, name)) for name in _HEADERS) + 1
    values = [""] * width
    values[col_to_index(page.layout.txn)] = row.txn
    values[col_to_index(page.layout.date)] = row.date if row.date is not None else ""
    values[col_to_index(page.layout.description)] = row.description
    amount = amount_override if amount_override is not None else row.amount
    if amount is None or amount == "":
        values[col_to_index(page.layout.amount)] = ""
    else:
        values[col_to_index(page.layout.amount)] = float(amount)
    values[col_to_index(page.layout.side)] = row.side or ""
    values[col_to_index(page.layout.document)] = row.document
    return values


def _corrections_by_cell(reconciler: Reconciler) -> Dict[Tuple[str, str], Dict[str, Any]]:
    corrections: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for resolution in reconciler.resolutions.values():
        if not resolution.adopted or resolution.current is None:
            continue
        key = (resolution.current.page_id, normalize_cell(resolution.current.cell))
        # Last write wins only in error; duplicate targets are already filtered.
        corrections[key] = {
            "errata_id": resolution.entry.errata_id,
            "cell": resolution.current.cell,
            "original_cell": resolution.entry.cell,
            "old": money_text(resolution.entry.old),
            "new": money_text(resolution.entry.new),
            "reason": resolution.reason,
        }
    return corrections


def _count_ledger_rows(reconciler: Reconciler) -> int:
    total = 0
    for page in reconciler.pages:
        total += len(page.rows)
    return total


def _row_corrections(
    reconciler: Reconciler,
) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], List[Dict[str, Any]]]:
    corrections: Dict[Tuple[str, str], Dict[str, Any]] = {}
    applied: List[Dict[str, Any]] = []
    for resolution in reconciler.resolutions.values():
        if not resolution.adopted or resolution.current is None:
            continue
        key = (resolution.current.page_id, normalize_cell(resolution.current.cell))
        item = {
            "errata_id": resolution.entry.errata_id,
            "page_id": resolution.current.page_id,
            "sheet": resolution.current.sheet,
            "cell": resolution.current.cell,
            "original_cell": resolution.entry.cell,
            "old": money_text(resolution.entry.old),
            "new": money_text(resolution.entry.new),
            "side": resolution.entry.side,
            "pair_id": resolution.entry.pair_id,
            "reason": resolution.reason,
        }
        corrections[key] = item
        applied.append(item)
    return corrections, applied


def apply_corrections(
    reconciler: Reconciler,
    source_workbook: str,
    output_workbook: str,
    *,
    version: str = "v-corrections",
) -> Dict[str, Any]:
    """Write a corrected workbook and return the application manifest."""
    xlwt = _import_xlwt()
    corrections, applied = _row_corrections(reconciler)
    book = xlwt.Workbook()
    sheets: Dict[str, str] = {}
    used_names = set()

    for page in reconciler.pages:
        name = page.sheet
        if name in used_names:
            # Same-named pages are distinct documents; suffix them so both
            # remain inspectable in the corrected workbook.
            name = "%s (%s)" % (page.sheet, page.page_id)
        while name in used_names:
            name += "_"
        used_names.add(name)
        sheet = book.add_sheet(name)
        sheets[page.page_id] = name
        values = _header_row(page.layout)
        for col_index, value in enumerate(values):
            sheet.write(0, col_index, value)
        for row in page.rows:
            correction = corrections.get((page.page_id, normalize_cell(row.amount_cell)))
            override = correction["new"] if correction is not None else None
            values = _row_values(page, row, override)
            for col_index, value in enumerate(values):
                sheet.write(row.row - 1, col_index, value)
    book.save(output_workbook)

    rejected = [
        {
            "errata_id": resolution.entry.errata_id,
            "status": resolution.status,
            "reason": resolution.reason,
        }
        for resolution in reconciler.resolutions.values()
        if not resolution.adopted
    ]
    manifest = {
        "schema": "gsb.errata-reconciliation-version/1",
        "version": version,
        "applied_at": _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat(),
        "source_workbook": os.path.abspath(source_workbook),
        "output_workbook": os.path.abspath(output_workbook),
        "output_sha256": _sha256(output_workbook),
        "row_count": _count_ledger_rows(reconciler),
        "sheets": sheets,
        "applied": sorted(applied, key=lambda item: item["errata_id"]),
        "rejected": sorted(rejected, key=lambda item: item["errata_id"]),
        "pairs": [decision.to_dict() for decision in reconciler.pair_decisions.values()],
        "origins": [origin.to_dict() for origin in reconciler.origins],
    }
    return manifest


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(path: str, manifest: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
