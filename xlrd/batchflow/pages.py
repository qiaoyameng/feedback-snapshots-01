"""Old-Excel page extraction, original-number identity and bounded storage."""

from __future__ import annotations

import io
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .journal import ResourceLedger
from .model import (
    PageData,
    PageIdentityError,
    page_key,
    sha256_bytes,
    sha256_file,
    safe_name,
    utc_now_iso,
)

MARKER_KEYS = {
    "page_no", "pageno", "page_number", "pagenumber", "page", "original_page",
    "original_page_no", "work_page", "work_page_no", "work_page_number",
    "sheet_no", "sheet_number", "sheet",
    "工作页原号", "工作页号", "工作页编号", "工作页", "原号", "原页号", "页号", "页码", "页",
}

_MARKER_VALUE_RE = re.compile(
    r"^\s*(?:工作页原号|工作页号|工作页编号|工作页|原页号|原号|页号|页码|页|"
    r"original\s*page(?:\s*(?:no|number))?|work\s*page(?:\s*(?:no|number))?|"
    r"page(?:\s*(?:no|number))?|sheet(?:\s*(?:no|number))?)\s*[:=：\-]?\s*"
    r"(.+?)\s*$",
    re.IGNORECASE,
)

_FILENAME_PAGE_PATTERNS = (
    re.compile(r"(?:工作页原号|工作页号|工作页|工作表|sheet|page|p)"
               r"[\s_\-:：]*0*(\d+)", re.IGNORECASE),
    re.compile(r"(?:^|[\s_\-.:：])0*(\d+)(?:[\s_\-.:：]|$)"),
)

_DEFAULT_SHEET_NAME_RE = re.compile(
    r"^(?:sheet|worksheet|工作表)[\s_\-]?0*1$", re.IGNORECASE
)


def _is_default_sheet_name(sheet_name: str) -> bool:
    return bool(_DEFAULT_SHEET_NAME_RE.match(str(sheet_name).strip()))


def resolve_identity(
    *,
    filename: str | None = None,
    sheet_names: list[str] | None = None,
    marker_pairs: list[tuple[Any, Any]] | None = None,
    hint_page_no: Any = None,
    sidecar: dict[str, Any] | None = None,
) -> tuple[Any, str, str]:
    """Resolve ``(raw_page_no, page_key, identity_source)`` for a page.

    Precedence: explicit call hint, sidecar metadata, filename convention,
    worksheet name, marker cell.  Returns ``(None, "", "unresolved")`` when no
    original number can be established; callers then route the file through
    the legacy single-page intake.
    """
    sidecar = sidecar or {}

    explicit = hint_page_no
    if explicit is None:
        for key in (
            "page_no", "page", "page_number", "original_page", "original_page_no",
            "work_page_no", "work_page", "sheet_no", "sheet_number",
            "工作页原号", "工作页号", "工作页编号", "原页号", "页号", "页码",
        ):
            if key in sidecar and sidecar[key] is not None:
                explicit = sidecar[key]
                break
    if explicit is not None and str(explicit).strip() != "":
        return explicit, page_key(explicit), "explicit" if hint_page_no is not None else "sidecar"

    if filename:
        stem = Path(filename).stem
        for pattern in _FILENAME_PAGE_PATTERNS:
            match = pattern.search(stem)
            if match:
                raw = match.group(1)
                return int(raw), page_key(raw), "filename"

    for sheet_name in sheet_names or []:
        if sheet_name is None:
            continue
        text = str(sheet_name).strip()
        if _is_default_sheet_name(text):
            continue
        key = page_key(text)
        if key and key != text.casefold():
            return sheet_name, key, "sheet-name"
        match = _FILENAME_PAGE_PATTERNS[0].search(text)
        if match:
            raw = match.group(1)
            return int(raw), page_key(raw), "sheet-name"

    for label, value in marker_pairs or []:
        resolved = _marker_pair_value(label, value)
        if resolved is not None:
            return resolved, page_key(resolved), "marker-cell"

    for label, value in marker_pairs or []:
        if isinstance(label, str):
            match = _MARKER_VALUE_RE.match(label)
            if match:
                candidate = match.group(1)
                key = page_key(candidate)
                if key:
                    return candidate, key, "marker-text"

    return None, "", "unresolved"


def _marker_pair_value(label: Any, value: Any) -> Any | None:
    if label is None:
        return None
    label_text = str(label).strip()
    folded = label_text.casefold().replace(" ", "").replace("_", "")
    marker_folded = {
        key.casefold().replace(" ", "").replace("_", "") for key in MARKER_KEYS
    }
    if folded in marker_folded:
        if value is not None and str(value).strip() != "":
            return value
        return None
    match = _MARKER_VALUE_RE.match(label_text)
    if match:
        candidate = match.group(1)
        if candidate:
            return candidate
    return None


def _sheet_marker_pairs(book: Any) -> list[tuple[Any, Any]]:
    pairs: list[tuple[Any, Any]] = []
    for sheet in book.sheets():
        for rowx in range(min(sheet.nrows, 20)):
            row_len = sheet.row_len(rowx)
            for colx in range(min(row_len, 8)):
                cell = sheet.cell(rowx, colx)
                if cell.ctype == 1 and isinstance(cell.value, str):
                    label = cell.value
                    value = None
                    if colx + 1 < row_len:
                        neighbour = sheet.cell(rowx, colx + 1)
                        if neighbour.ctype != 0 and neighbour.value != "":
                            value = neighbour.value
                    pairs.append((label, value))
    return pairs


def extract_page_data(
    source: str | Path | bytes,
    *,
    source_name: str | None = None,
    hint_page_no: Any = None,
    sidecar: dict[str, Any] | None = None,
    logfile: Any = None,
) -> PageData:
    """Parse one old XLS page transmission into a JSON-safe :class:`PageData`.

    The xlrd workbook is released immediately; only the extracted primitive
    rows survive, so the parsed complete page can be spilled to disk and the
    caller can bound the number of resident pages.
    """
    import xlrd

    if isinstance(source, (str, Path)):
        path = Path(source)
        data = path.read_bytes()
        source_name = source_name or path.name
        source_path = str(path.resolve())
        filename = path.name
    else:
        data = bytes(source)
        source_name = source_name or "page.xls"
        source_path = None
        filename = source_name

    if logfile is None:
        logfile = io.StringIO()

    try:
        book = xlrd.open_workbook(
            file_contents=data,
            logfile=logfile,
            use_mmap=False,
            ragged_rows=True,
        )
    except Exception as exc:
        raise PageIdentityError("Cannot read old Excel page %s: %s" % (source_name, exc)) from exc

    try:
        sheet_names = list(book.sheet_names())
        primary = book.sheet_by_index(0)
        rows: list[list[Any]] = []
        ncols = 0
        for rowx in range(primary.nrows):
            row = []
            for colx in range(primary.row_len(rowx)):
                cell = primary.cell(rowx, colx)
                row.append(_json_safe_cell(cell.ctype, cell.value))
            rows.append(row)
            ncols = max(ncols, len(row))
        marker_pairs = _sheet_marker_pairs(book)
    finally:
        book.release_resources()

    page_no, page_key, identity_source = resolve_identity(
        filename=filename,
        sheet_names=sheet_names,
        marker_pairs=marker_pairs,
        hint_page_no=hint_page_no,
        sidecar=sidecar,
    )

    checksum = sha256_bytes(data)
    return PageData(
        page_no=page_no,
        page_key=page_key,
        source_name=source_name,
        sha256=checksum,
        size=len(data),
        rows=rows,
        nrows=len(rows),
        ncols=ncols,
        identity_source=identity_source,
        arrived_at=utc_now_iso(),
        sheet_names=sheet_names,
        source_path=source_path,
    )


def _json_safe_cell(ctype: int, value: Any) -> Any:
    import xlrd

    if ctype == xlrd.XL_CELL_NUMBER:
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value
    if ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(value)
    if ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return ""
    if ctype == xlrd.XL_CELL_DATE:
        try:
            from xlrd import xldate_as_datetime

            return xldate_as_datetime(value, 0).isoformat()
        except Exception:
            return value
    if ctype == xlrd.XL_CELL_ERROR:
        return "ERROR:%s" % value
    return value


class PageStore:
    """Spool complete pages to disk and keep at most ``resident_limit`` in RAM.

    The in-memory portion is an LRU cache of :class:`PageData` objects.  Every
    transition is reported through the :class:`ResourceLedger` so acceptance
    can audit the resident-page high water mark from ``resources.jsonl``.
    """

    def __init__(self, root: str | Path, *, resident_limit: int = 3,
                 ledger: ResourceLedger | None = None):
        self.root = Path(root)
        self.data_dir = self.root / "data"
        self.origin_dir = self.root / "origin"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.origin_dir.mkdir(parents=True, exist_ok=True)
        self.resident_limit = max(1, int(resident_limit))
        self.ledger = ledger or ResourceLedger(
            self.root.parent / "logs" / "resources.jsonl",
            self.root.parent / "resource_report.json",
            resident_limit=self.resident_limit,
        )
        self._cache: "OrderedDict[str, PageData]" = OrderedDict()
        self._spilled = len(list(self.data_dir.glob("*.json")))
        self.ledger.spilled = max(self.ledger.spilled, self._spilled)

    def data_path(self, page_key: str) -> Path:
        return self.data_dir / ("%s.json" % safe_name(page_key, "page"))

    def origin_path(self, page_key: str, source_name: str) -> Path:
        return self.origin_dir / ("%s__%s" % (safe_name(page_key, "page"), safe_name(source_name)))

    def save_original(self, page_key: str, source_name: str, data: bytes) -> Path:
        target = self.origin_path(page_key, source_name)
        if not target.exists():
            target.write_bytes(data)
        return target

    def put(self, page: PageData) -> PageData:
        from .model import atomic_write_json

        atomic_write_json(self.data_path(page.page_key), page.to_dict())
        self._spilled = len(list(self.data_dir.glob("*.json")))
        page.origin_artifact = self.origin_path(page.page_key, page.source_name).name \
            if self.origin_path(page.page_key, page.source_name).exists() else page.origin_artifact
        self._cache[page.page_key] = page
        self._cache.move_to_end(page.page_key)
        while len(self._cache) > self.resident_limit:
            evicted_key, _evicted = self._cache.popitem(last=False)
            self.ledger.record(
                "page_cache", event="evict", page_key=evicted_key,
                resident=len(self._cache), peak=self.ledger.peak,
                limit=self.resident_limit, spilled=self._spilled,
                reason="lru-bound",
            )
        self.ledger.set_resident(
            len(self._cache), event="resident", page_key=page.page_key,
            peak=self.ledger.peak, limit=self.resident_limit, spilled=self._spilled,
            identity_source=page.identity_source,
        )
        return page

    def get(self, page_key: str) -> PageData:
        if page_key in self._cache:
            page = self._cache[page_key]
            self._cache.move_to_end(page_key)
            return page
        path = self.data_path(page_key)
        if not path.exists():
            raise KeyError("Spilled page not found: %s" % page_key)
        page = PageData.from_dict(__import__("json").loads(path.read_text(encoding="utf-8")))
        self._cache[page_key] = page
        self._cache.move_to_end(page_key)
        while len(self._cache) > self.resident_limit:
            evicted_key, _evicted = self._cache.popitem(last=False)
            self.ledger.record(
                "page_cache", event="evict", page_key=evicted_key,
                resident=len(self._cache), peak=self.ledger.peak,
                limit=self.resident_limit, spilled=self._spilled,
                reason="lru-bound",
            )
        self.ledger.set_resident(
            len(self._cache), event="resident", page_key=page_key,
            peak=self.ledger.peak, limit=self.resident_limit, spilled=self._spilled,
            reason="cache-load",
        )
        return page

    def peek(self, page_key: str) -> PageData | None:
        return self._cache.get(page_key)

    def evict(self, page_key: str) -> None:
        if page_key in self._cache:
            del self._cache[page_key]
            self.ledger.record(
                "page_cache", event="evict", page_key=page_key,
                resident=len(self._cache), peak=self.ledger.peak,
                limit=self.resident_limit, spilled=self._spilled,
                reason="explicit",
            )

    def resident_keys(self) -> list[str]:
        return list(self._cache.keys())

    @property
    def resident_count(self) -> int:
        return len(self._cache)

    @property
    def peak_resident(self) -> int:
        return self.ledger.peak

    @property
    def spilled_count(self) -> int:
        return self._spilled

    def all_keys(self) -> list[str]:
        return sorted(path.stem for path in self.data_dir.glob("*.json"))

    def verify_origin(self, page: PageData) -> bool:
        if not page.origin_artifact:
            return False
        target = self.origin_dir / page.origin_artifact
        return target.exists() and sha256_file(target) == page.sha256

    def write_intake_receipt(self, page: PageData, *, batches: list[str],
                             source_path: str | None = None) -> dict[str, Any]:
        """Persist a collection receipt for one fully received page.

        A per-page JSON receipt is written under ``pages/receipts/`` and an
        append-only line is added to ``pages/intake_receipts.jsonl`` so the
        actual collection receipts can be audited independently of the event
        log.
        """
        from .model import append_jsonl, atomic_write_json

        receipts_dir = self.root / "receipts"
        receipts_dir.mkdir(parents=True, exist_ok=True)
        receipt_id = "INTAKE-%s-%s" % (safe_name(page.page_key, "page"), page.sha256.split(":", 1)[-1][:12])
        record = {
            "schema": "batchflow.intake-receipt/1",
            "receipt_id": receipt_id,
            "receipt_type": "collection-intake",
            "received_at": page.arrived_at,
            "page_no": page.page_no,
            "page_key": page.page_key,
            "identity_source": page.identity_source,
            "source_name": page.source_name,
            "source_path": source_path or page.source_path,
            "sha256": page.sha256,
            "size": page.size,
            "nrows": page.nrows,
            "ncols": page.ncols,
            "sheet_names": page.sheet_names,
            "batches": list(batches),
            "data_artifact": str(self.data_path(page.page_key).relative_to(self.root.parent)),
            "origin_artifact": page.origin_artifact,
        }
        atomic_write_json(receipts_dir / ("%s.receipt.json" % safe_name(page.page_key, "page")), record)
        append_jsonl(self.root / "intake_receipts.jsonl", record)
        return record
