"""Readers for the published worksheets and the supporting transfer files.

Only ``.xls`` workbooks are read through :mod:`xlrd`; the errata, permits and
approvals are plain-text/JSON sidecars so they can be diffed and signed.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import xlrd

from .model import (
    Approval,
    ErrataEntry,
    LedgerRow,
    Layout,
    MovementPermit,
    Page,
    ReconError,
    coerce_list,
    col_to_index,
    key_text,
    money,
    normalize_cell,
    normalize_side,
    text_value,
)


def _cell_text(sheet: xlrd.sheet.Sheet, row: int, col: int) -> Any:
    if row < 0 or row >= sheet.nrows or col < 0 or col >= sheet.ncols:
        return None
    return sheet.cell_value(row, col)


def _read_cell(sheet: xlrd.sheet.Sheet, address: str) -> Any:
    row, col = _parse(address)
    return _cell_text(sheet, row, col)


def _parse(address: str) -> Tuple[int, int]:
    from .model import parse_cell

    return parse_cell(address)


def read_sheet(
    path: str,
    sheet_name: Optional[str] = None,
    *,
    page_id: Optional[str] = None,
    layout: Optional[Layout] = None,
    header_row: int = 1,
    revision: Optional[str] = None,
) -> Page:
    """Read one worksheet into a :class:`Page`.

    ``header_row`` is 1-based.  Data starts on the following row.  Rows whose
    amount column is blank are kept only when they carry a transaction or
    document identifier, which is how ordinary trailing/blank rows stay out of
    the report without shifting the coordinates.
    """
    if not os.path.isfile(path):
        raise ReconError("worksheet not found: %s" % (path,))
    book = xlrd.open_workbook(path, on_demand=True)
    if sheet_name is None:
        names = book.sheet_names()
        if len(names) != 1:
            raise ReconError(
                "workbook %s has %d sheets; pass --sheet" % (path, len(names))
            )
        sheet_name = names[0]
    try:
        sheet = book.sheet_by_name(sheet_name)
    except Exception as exc:  # xlrd raises XLRDError
        raise ReconError("no sheet %r in %s" % (sheet_name, path)) from exc
    layout = layout or Layout()
    page = Page(
        page_id=page_id or sheet_name,
        sheet=sheet_name,
        path=os.path.abspath(path),
        layout=layout,
        revision=revision,
    )
    for row_index in range(header_row, sheet.nrows):
        row_number = row_index + 1
        values = {
            "txn": _cell_text(sheet, row_index, col_to_index(layout.txn)),
            "date": _cell_text(sheet, row_index, col_to_index(layout.date)),
            "description": _cell_text(sheet, row_index, col_to_index(layout.description)),
            "amount": _cell_text(sheet, row_index, col_to_index(layout.amount)),
            "side": _cell_text(sheet, row_index, col_to_index(layout.side)),
            "document": _cell_text(sheet, row_index, col_to_index(layout.document)),
        }
        amount = money(values["amount"]) if text_value(values["amount"]) else None
        txn = text_value(values["txn"])
        document = text_value(values["document"])
        if amount is None and not txn and not document:
            continue
        page.rows.append(
            LedgerRow(
                page_id=page.page_id,
                sheet=sheet_name,
                row=row_number,
                txn=txn,
                date=values["date"],
                description=text_value(values["description"]),
                amount=amount,
                side=normalize_side(values["side"]),
                document=document,
                values=values,
            )
        )
    page.__post_init__()
    return page


def read_pages(
    path: str,
    *,
    sheet_names: Optional[Sequence[str]] = None,
    layout: Optional[Layout] = None,
    header_row: int = 1,
    page_id: Optional[str] = None,
) -> List[Page]:
    """Read every named sheet (or a single sheet) from one workbook."""
    if not os.path.isfile(path):
        raise ReconError("workbook not found: %s" % (path,))
    book = xlrd.open_workbook(path, on_demand=True)
    chosen = list(sheet_names) if sheet_names else book.sheet_names()
    pages = []
    for name in chosen:
        if name not in book.sheet_names():
            raise ReconError("no sheet %r in %s" % (name, path))
        page = read_sheet(
            path,
            name,
            page_id=page_id or name,
            layout=layout,
            header_row=header_row,
        )
        pages.append(page)
    return pages


# ---------------------------------------------------------------------------
# TXT errata
# ---------------------------------------------------------------------------

_DELIMITED = re.compile(r"\s*(?:\||\t|;)\s*")
_KEY_VALUE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*[=:]\s*(\S.*)")

_FIELD_ALIASES = {
    "errata_id": "errata_id",
    "errata": "errata_id",
    "correction_id": "errata_id",
    "id": "errata_id",
    "cell": "cell",
    "at": "cell",
    "ref": "cell",
    "page": "page_id",
    "page_id": "page_id",
    "sheet": "sheet",
    "sheet_name": "sheet",
    "txn": "txn",
    "transaction": "txn",
    "trade": "txn",
    "old": "old",
    "old_amount": "old",
    "was": "old",
    "new": "new",
    "new_amount": "new",
    "to": "new",
    "side": "side",
    "dr_cr": "side",
    "pair": "pair_id",
    "pair_id": "pair_id",
    "pair_key": "pair_id",
    "document": "document",
    "doc": "document",
    "document_no": "document",
    "approval": "approval_id",
    "approval_id": "approval_id",
    "approval_key": "approval_id",
    "ticket": "ticket_id",
    "ticket_id": "ticket_id",
    "permit": "permit_id",
    "permit_id": "permit_id",
    "movement": "permit_id",
}



def _split_line(line: str) -> List[str]:
    return [part.strip() for part in _DELIMITED.split(line.strip()) if part.strip()]


def _parse_value_tokens(tokens: Sequence[str]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for token in tokens:
        match = _KEY_VALUE.match(token)
        if not match:
            continue
        key, value = match.groups()
        canonical = _FIELD_ALIASES.get(key.lower())
        if canonical:
            result[canonical] = value.strip()
        elif key.strip().lower() == "side" or key.strip().lower() in ("dr_cr",):
            result["side"] = value.strip()
    # A bare side label is a common shorthand in TXT errata.
    for token in tokens:
        if "=" in token or ":" in token:
            continue
        canonical_side = token.strip().lower()
        if canonical_side in {"debit", "credit", "dr", "cr", "借", "贷", "借方", "贷方"}:
            result.setdefault("side", token.strip())
    return result


def parse_errata_text(text: str, source: str = "<errata>") -> List[ErrataEntry]:
    """Parse the TXT errata.

    The accepted shape is intentionally forgiving because the sidecar is
    supplied by operators rather than this tool.  A line may be:

    * ``E-1 | page=MAIN | sheet=JOURNAL | cell=D10 | txn=T-1 | old=10 |
      new=12 | side=debit | pair=P-1``
    * a header row followed by delimited data rows, where ``cell`` is a header
    * a whole JSON object per line.
    """
    entries: List[ErrataEntry] = []
    header: Optional[List[str]] = None
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            # A leading ``[`` may be a delimited header, not JSON.
            payload = None
        if payload is not None:
            for item in payload if isinstance(payload, list) else [payload]:
                entries.append(_entry_from_mapping(item, source, 0))
            return entries

    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#"):
            candidate = line.lstrip("#").strip()
            tokens = [token.strip() for token in _DELIMITED.split(candidate) if token.strip()]
            if tokens and all(token.lower() in _FIELD_ALIASES for token in tokens):
                header = [_FIELD_ALIASES[token.lower()] for token in tokens]
            continue
        if line.startswith("["):
            candidate = line.strip("[]")
            tokens = [
                token.strip()
                for token in (_DELIMITED.split(candidate) if _DELIMITED.search(candidate) else candidate.split(","))
                if token.strip()
            ]
            header = [_FIELD_ALIASES.get(token.lower(), token.lower()) for token in tokens]
            continue
        tokens = _split_line(line)
        if (
            header is None
            and len(tokens) >= 2
            and "cell" in [token.lower() for token in tokens]
            and all(token.lower() in _FIELD_ALIASES for token in tokens)
        ):
            header = [_FIELD_ALIASES[token.lower()] for token in tokens]
            continue
        fields = _parse_value_tokens(tokens)
        has_assignment = any("=" in token or ":" in token for token in tokens)
        if fields and "cell" in fields:
            if "errata_id" not in fields and tokens and "=" not in tokens[0] and ":" not in tokens[0]:
                fields["errata_id"] = tokens[0]
            entries.append(_entry_from_mapping(fields, source, line_number))
            continue
        if fields and has_assignment:
            if "cell" not in fields:
                raise ReconError(
                    "%s:%d: errata line has no cell address" % (source, line_number)
                )
            entries.append(_entry_from_mapping(fields, source, line_number))
            continue
        if header is not None:
            parts = tokens
            if len(parts) < len(header) and "," in line:
                parts = [part.strip() for part in line.split(",")]
            if len(parts) < len(header):
                raise ReconError(
                    "%s:%d: expected %d fields, found %d"
                    % (source, line_number, len(header), len(parts))
                )
            mapping = dict(zip(header, parts))
            entries.append(_entry_from_mapping(mapping, source, line_number))
            continue
        raise ReconError("%s:%d: cannot interpret errata line" % (source, line_number))
    return entries


def _entry_from_mapping(mapping: Dict[str, Any], source: str, line: int) -> ErrataEntry:
    canonical: Dict[str, Any] = {}
    for key, value in mapping.items():
        if value is None:
            continue
        alias = _FIELD_ALIASES.get(str(key).strip().lower(), str(key).strip().lower())
        if alias in {
            "errata_id",
            "cell",
            "page_id",
            "sheet",
            "txn",
            "old",
            "new",
            "side",
            "pair_id",
            "document",
            "approval_id",
            "ticket_id",
            "permit_id",
        }:
            canonical[alias] = value
    cell = canonical.get("cell")
    if not cell:
        raise ReconError("%s:%d: errata entry missing cell" % (source, line))
    errata_id = text_value(canonical.get("errata_id")) or "ERRATA-%s-%s" % (
        normalize_cell(str(cell)),
        line,
    )
    pair_id = text_value(canonical.get("pair_id"))
    approval_id = text_value(canonical.get("approval_id"))
    ticket_id = text_value(canonical.get("ticket_id")) or pair_id
    return ErrataEntry(
        errata_id=errata_id,
        cell=normalize_cell(str(cell)),
        page_id=text_value(canonical.get("page_id")) or None,
        sheet=text_value(canonical.get("sheet")) or None,
        txn=text_value(canonical.get("txn")),
        old=money(canonical.get("old")) if text_value(canonical.get("old")) else None,
        new=money(canonical.get("new")) if text_value(canonical.get("new")) else None,
        side=normalize_side(canonical.get("side")),
        pair_id=pair_id,
        document=text_value(canonical.get("document")),
        approval_id=approval_id,
        ticket_id=ticket_id,
        permit_id=text_value(canonical.get("permit_id")),
        source_line=line,
        raw={str(k): text_value(v) for k, v in canonical.items()},
    )


def read_errata(path: str) -> List[ErrataEntry]:
    if not os.path.isfile(path):
        raise ReconError("errata file not found: %s" % (path,))
    with open(path, "r", encoding="utf-8-sig") as handle:
        return parse_errata_text(handle.read(), source=path)


def group_pairs(entries: Iterable[ErrataEntry]) -> Dict[str, List[ErrataEntry]]:
    """Group errata that share a pair/approval/ticket key."""
    groups: Dict[str, List[ErrataEntry]] = {}
    for entry in entries:
        key = entry.pair_id or entry.approval_id or entry.ticket_id
        if key:
            groups.setdefault(key, []).append(entry)
    return groups


# ---------------------------------------------------------------------------
# Permits and approvals
# ---------------------------------------------------------------------------

_PERMIT_ALIASES = {
    "id": "permit_id",
    "permit": "permit_id",
    "permit_id": "permit_id",
    "from": "from_cell",
    "from_cell": "from_cell",
    "old_cell": "from_cell",
    "to": "to_cell",
    "to_cell": "to_cell",
    "new_cell": "to_cell",
    "page": "page_id",
    "page_id": "page_id",
    "sheet": "sheet",
    "txn": "txn",
    "document": "document",
    "doc": "document",
    "amount": "amount",
    "scope": "scope",
    "signed_by": "signed_by",
    "signer": "signed_by",
    "signed_at": "signed_at",
    "signed": "signed_at",
    "signature": "signature",
    "sig": "signature",
}

_APPROVAL_ALIASES = {
    "id": "approval_id",
    "approval": "approval_id",
    "approval_id": "approval_id",
    "approval_key": "approval_key",
    "key": "approval_key",
    "ticket": "ticket_id",
    "ticket_id": "ticket_id",
    "pair": "pair_id",
    "pair_id": "pair_id",
    "side": "side",
    "amount": "amount",
    "document": "document",
    "doc": "document",
    "status": "status",
    "state": "status",
    "processed_at": "processed_at",
    "at": "processed_at",
    "signature": "signature",
}


def _load_sidecar(path: str) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        raise ReconError("sidecar not found: %s" % (path,))
    with open(path, "r", encoding="utf-8-sig") as handle:
        text = handle.read()
    stripped = text.lstrip()
    if stripped.startswith("["):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ReconError("%s: invalid JSON: %s" % (path, exc)) from exc
        if not isinstance(payload, list):
            raise ReconError("%s: expected a JSON array" % (path,))
        return payload
    if stripped.startswith("{"):
        records = []
        for line_number, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ReconError("%s:%d: invalid JSON: %s" % (path, line_number, exc)) from exc
        return records
    rows = []
    header: Optional[List[str]] = None
    for line_number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = _split_line(line)
        if line.startswith("["):
            header = [
                _FIELD_ALIASES.get(token.lower(), token.lower())
                for token in _DELIMITED.split(line.strip("[]"))
                if token.strip()
            ]
            continue
        mapping = _parse_value_tokens(parts)
        if mapping:
            rows.append(mapping)
            continue
        if header:
            rows.append(dict(zip(header, parts)))
    return rows


def _canonical_mapping(mapping: Dict[str, Any], aliases: Dict[str, str]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in mapping.items():
        canonical = aliases.get(str(key).strip().lower())
        if canonical:
            result[canonical] = value
    return result


def read_permits(path: str) -> List[MovementPermit]:
    records = _load_sidecar(path)
    permits = []
    for record in records:
        if not isinstance(record, dict):
            raise ReconError("%s: permit record is not an object" % (path,))
        canonical = _canonical_mapping(record, _PERMIT_ALIASES)
        permit_id = text_value(canonical.get("permit_id"))
        from_cell = text_value(canonical.get("from_cell"))
        to_cell = text_value(canonical.get("to_cell"))
        if not permit_id:
            raise ReconError("%s: permit missing permit_id" % (path,))
        if not from_cell or not to_cell:
            raise ReconError("%s: permit %s missing from/to cell" % (path, permit_id))
        permit = MovementPermit(
            permit_id=permit_id,
            from_cell=from_cell,
            to_cell=to_cell,
            page_id=text_value(canonical.get("page_id")) or None,
            sheet=text_value(canonical.get("sheet")) or None,
            txn=text_value(canonical.get("txn")),
            document=text_value(canonical.get("document")),
            amount=money(canonical.get("amount")) if text_value(canonical.get("amount")) else None,
            scope=coerce_list(canonical.get("scope")),
            signed_by=text_value(canonical.get("signed_by")),
            signed_at=text_value(canonical.get("signed_at")),
            signature=text_value(canonical.get("signature")),
            raw=dict(record),
        )
        permits.append(permit)
    return permits


def read_approvals(path: str) -> List[Approval]:
    records = _load_sidecar(path)
    approvals = []
    for record in records:
        if not isinstance(record, dict):
            raise ReconError("%s: approval record is not an object" % (path,))
        canonical = _canonical_mapping(record, _APPROVAL_ALIASES)
        approval_id = text_value(canonical.get("approval_id"))
        if not approval_id:
            raise ReconError("%s: approval record missing approval_id" % (path,))
        approvals.append(
            Approval(
                approval_id=approval_id,
                approval_key=text_value(canonical.get("approval_key")),
                ticket_id=text_value(canonical.get("ticket_id")),
                pair_id=text_value(canonical.get("pair_id")),
                side=normalize_side(canonical.get("side")),
                amount=money(canonical.get("amount")) if text_value(canonical.get("amount")) else None,
                document=text_value(canonical.get("document")),
                status=text_value(canonical.get("status")) or "approved",
                processed_at=text_value(canonical.get("processed_at")),
                signature=text_value(canonical.get("signature")),
                raw=dict(record),
            )
        )
    return approvals


# ---------------------------------------------------------------------------
# Original-document index
# ---------------------------------------------------------------------------


def build_origin_index(
    pages: Sequence[Page],
    original: Optional[Dict[str, Any]] = None,
    *,
    original_path: Optional[str] = None,
) -> List["OriginRecord"]:
    """Locate original-document cells in the current sheets.

    ``original`` is a JSON object or list describing original cells.  It maps
    an original coordinate (``page_id``/``sheet``/``cell``) to transaction and
    document identifiers.  Matching against the current pages uses those
    identifiers first, then the sheet/cell if a page is unchanged.
    """
    from .model import OriginRecord

    if original is None and original_path:
        with open(original_path, "r", encoding="utf-8-sig") as handle:
            original = json.load(handle)
    if original is None:
        original = []
    if isinstance(original, dict):
        records = original.get("cells") or original.get("records") or []
    else:
        records = original
    results: List[OriginRecord] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        page_id = text_value(record.get("page_id") or record.get("page"))
        sheet = text_value(record.get("sheet") or page_id)
        cell = text_value(record.get("cell") or record.get("at"))
        txn = text_value(record.get("txn") or record.get("transaction"))
        document = text_value(record.get("document") or record.get("doc"))
        amount = money(record.get("amount")) if text_value(record.get("amount")) else None
        if not cell:
            continue
        matches = []
        for page in pages:
            if page_id and key_text(page.page_id) != key_text(page_id):
                if key_text(page.sheet) != key_text(page_id):
                    continue
            if sheet and key_text(page.sheet) != key_text(sheet) and key_text(page.page_id) != key_text(sheet):
                if key_text(page.page_id) != key_text(page_id):
                    continue
            for row in page.rows:
                if txn and key_text(row.txn) == key_text(txn):
                    matches.append((page, row))
                elif document and key_text(row.document) == key_text(document):
                    matches.append((page, row))
        if not matches:
            results.append(
                OriginRecord(
                    page_id=page_id or sheet,
                    sheet=sheet,
                    original_cell=normalize_cell(cell),
                    txn=txn,
                    document=document,
                    original_amount=amount,
                    current_page_id=None,
                    current_sheet=None,
                    current_cell=None,
                    current_amount=None,
                    status="missing",
                    detail="no transaction/document match in current sheets",
                )
            )
            continue
        for page, row in matches:
            results.append(
                OriginRecord(
                    page_id=page_id or page.page_id,
                    sheet=sheet or page.sheet,
                    original_cell=normalize_cell(cell),
                    txn=txn or row.txn,
                    document=document or row.document,
                    original_amount=amount,
                    current_page_id=page.page_id,
                    current_sheet=page.sheet,
                    current_cell=row.amount_cell,
                    current_amount=row.amount,
                    status="moved" if row.amount_cell != normalize_cell(cell) else "unchanged",
                    detail="matched by %s" % ("transaction" if txn else "document"),
                )
            )
    return results


def origin_index_from_pages(pages: Sequence[Page]) -> Dict[str, Any]:
    """Build a simple original-document manifest from the current pages."""
    return {
        "cells": [
            {
                "page_id": page.page_id,
                "sheet": page.sheet,
                "cell": row.amount_cell,
                "txn": row.txn,
                "document": row.document,
                "amount": str(row.amount) if row.amount is not None else None,
            }
            for page in pages
            for row in page.rows
        ]
    }
