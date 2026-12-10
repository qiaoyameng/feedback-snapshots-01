"""回执凭据加载：支持 JSON / JSONL / CSV / XLS(X)，统一映射为 ReceiptEvent。

回执是独立于原 XLS 的凭据流，携带两个时间轴：
``received_at``（回执实际收到的时间，决定封存账能否使用该凭据）与
``effective_at``（签批真正生效的业务时点，决定归档排序与生效曲线）。
"""

from __future__ import annotations

import csv
import glob as glob_module
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

import xlrd

from .model import EventKind, ReceiptEvent, normalize_amount, parse_business_time
from .xls_source import _build_header_index, canonical_page_id, resolve_page_identity


TIME_FIELDS = ("received_at", "effective_at")


def parse_row_number(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        return number if number > 0 else None
    match = re.search(r"(\d+)", str(value))
    return int(match.group(1)) if match else None


def _resolve_page(raw: dict[str, Any], sheet_roles: Optional[dict[str, str]]) -> tuple[str, str, str]:
    page_token = (
        raw.get("page_id") or raw.get("page") or raw.get("页面") or raw.get("页")
        or raw.get("所属页") or raw.get("页签") or raw.get("sheet") or ""
    )
    sheet_name = str(raw.get("sheet_name") or raw.get("sheet") or page_token or "").strip()
    mapped_role = (sheet_roles or {}).get(sheet_name) if sheet_name else None
    id_token = mapped_role or page_token or sheet_name
    page_id, role = canonical_page_id(id_token)
    if not sheet_name:
        sheet_name = {"jia": "甲页", "yi": "乙页"}.get(page_id, page_id)
    elif sheet_name.lower() in ("jia", "yi", "a", "b", "pagea", "pageb"):
        sheet_name = {"jia": "甲页", "yi": "乙页"}.get(page_id, sheet_name)
    return page_id, sheet_name, role


def _amount_mode(raw: dict[str, Any]) -> str:
    mode = str(raw.get("amount_mode") or raw.get("mode") or raw.get("变动方式") or raw.get("金额方式") or "").strip().lower()
    if mode in ("add", "append", "increment"):
        return "add"
    if mode in ("set", "replace", "full"):
        return "set"
    if mode in ("delta", "signed", "change"):
        return "delta"
    text = str(raw.get("amount_mode") or "")
    if "追加" in text or "新增成分" in text:
        return "add"
    if "整行" in text or "覆盖" in text:
        return "set"
    return "delta"


def event_from_mapping(raw: dict[str, Any], source_file: str = "", source_row: Optional[int] = None,
                       sheet_roles: Optional[dict[str, str]] = None,
                       default_received_at: Optional[datetime] = None) -> ReceiptEvent:
    kind_value = raw.get("kind") or raw.get("event_type") or raw.get("类型") or raw.get("事件类型") or raw.get("事件")
    kind = EventKind.normalize(kind_value)
    datemode = int(raw.get("_datemode") or 0)
    received_at = parse_business_time(
        raw.get("received_at") or raw.get("收到时间") or raw.get("收件时间") or raw.get("回执时间") or raw.get("收到时点"),
        datemode,
    )
    effective_at = parse_business_time(
        raw.get("effective_at") or raw.get("生效时间") or raw.get("业务时点") or raw.get("签批生效时间")
        or raw.get("审批生效时间") or raw.get("signed_at") or raw.get("签批时间") or raw.get("审批时间"),
        datemode,
    )
    if effective_at is None:
        effective_at = received_at
    if received_at is None:
        received_at = effective_at or default_received_at or datetime.now()
    page_id, sheet_name, role = _resolve_page(raw, sheet_roles)
    event_id = str(raw.get("event_id") or raw.get("id") or raw.get("事件编号") or raw.get("事件ID")
                   or raw.get("流水号") or raw.get("回执流水") or "").strip()
    receipt_no = str(raw.get("receipt_no") or raw.get("回执编号") or raw.get("回执号") or raw.get("回执") or "").strip()
    doc_name = str(raw.get("doc_name") or raw.get("单据名称") or raw.get("名称") or raw.get("理赔名称") or "").strip()
    doc_no = str(raw.get("doc_no") or raw.get("单据编号") or raw.get("单据号") or raw.get("编号") or raw.get("赔案号") or "").strip()
    account = str(raw.get("account") or raw.get("收款账号") or raw.get("账号") or raw.get("银行账号") or "").strip()
    amount_raw = raw.get("amount") if raw.get("amount") is not None else raw.get("金额") or raw.get("理赔金额")
    amount = normalize_amount(amount_raw) if amount_raw not in (None, "") else None
    signer = str(raw.get("signer") or raw.get("签批人") or raw.get("审批人") or raw.get("签字人") or "").strip()
    reason = str(raw.get("reason") or raw.get("reason") or raw.get("备注") or raw.get("说明") or raw.get("原因") or "").strip()
    row_number = parse_row_number(raw.get("row_number") or raw.get("row") or raw.get("行号") or raw.get("原行号") or raw.get("行"))
    event = ReceiptEvent(
        kind=kind,
        received_at=received_at,
        effective_at=effective_at,
        page_id=page_id,
        sheet_name=sheet_name,
        row_number=row_number,
        doc_name=doc_name,
        doc_no=doc_no,
        account=account,
        amount=amount,
        signer=signer,
        reason=reason,
        receipt_no=receipt_no,
        event_id=event_id,
        amount_mode=_amount_mode(raw),
        source_file=source_file,
        source_row=source_row,
        raw={k: v for k, v in raw.items() if not str(k).startswith("_")},
    )
    return event


@dataclass
class ReceiptSource:
    events: list[ReceiptEvent] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)

    def dedup(self) -> tuple[list[ReceiptEvent], list[ReceiptEvent]]:
        seen: dict[str, ReceiptEvent] = {}
        duplicates: list[ReceiptEvent] = []
        for event in self.events:
            if event.dedup_key in seen:
                duplicates.append(event)
            else:
                seen[event.dedup_key] = event
        return list(seen.values()), duplicates


def _iter_path_files(paths: Iterable[str]) -> list[str]:
    files: list[str] = []
    for item in paths:
        if not item:
            continue
        if any(token in item for token in ("*", "?", "[")):
            files.extend(sorted(glob_module.glob(item)))
        elif os.path.isdir(item):
            for root, _dirs, names in os.walk(item):
                for name in sorted(names):
                    if name.lower().endswith((".json", ".jsonl", ".csv", ".xls", ".xlsx")) and not name.startswith("~$"):
                        files.append(os.path.join(root, name))
        elif os.path.exists(item):
            files.append(item)
    return sorted(dict.fromkeys(os.path.abspath(path) for path in files))


def _load_json_file(path: str) -> list[dict[str, Any]]:
    with open(path, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("events", "receipts", "items", "records", "回执", "事件"):
            if isinstance(data.get(key), list):
                return [item for item in data[key] if isinstance(item, dict)]
        return [data]
    return []


def _load_jsonl_file(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number} 不是合法 JSON：{exc}") from exc
            if isinstance(item, dict):
                rows.append(item)
    return rows


def _load_csv_file(path: str) -> list[dict[str, Any]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        return [dict(row) for row in reader]


def _load_xls_file(path: str) -> list[dict[str, Any]]:
    if path.lower().endswith(".xlsx"):
        import openpyxl

        workbook = openpyxl.load_workbook(path, data_only=True)
        rows: list[dict[str, Any]] = []
        for worksheet in workbook.worksheets:
            matrix = [list(row) for row in worksheet.iter_rows(values_only=True)]
            rows.extend(_matrix_to_dicts(matrix, source_sheet=worksheet.title))
        return rows
    workbook = xlrd.open_workbook(path)
    rows: list[dict[str, Any]] = []
    for sheet in workbook.sheets():
        matrix = []
        for rowx in range(sheet.nrows):
            matrix.append([sheet.cell_value(rowx, colx) for colx in range(sheet.ncols)])
        rows.extend(_matrix_to_dicts(matrix, source_sheet=sheet.name, datemode=workbook.datemode))
    return rows


def _matrix_to_dicts(matrix: list[list[Any]], source_sheet: str = "", datemode: int = 0) -> list[dict[str, Any]]:
    if not matrix:
        return []
    header_rowx, _header_index = _find_header_matrix_simple(matrix)
    if header_rowx is None:
        header_rowx = 0
    headers = matrix[header_rowx]
    rows: list[dict[str, Any]] = []
    for offset, raw_row in enumerate(matrix[header_rowx + 1:], start=header_rowx + 2):
        record: dict[str, Any] = {"_source_sheet": source_sheet, "_datemode": datemode, "_source_row": offset}
        for colx, value in enumerate(raw_row):
            if value is None or value == "":
                continue
            header = headers[colx] if colx < len(headers) else None
            key = str(header).strip() if header is not None and str(header).strip() else f"col_{colx}"
            if isinstance(value, float) and value.is_integer() and key in ("row_number", "row", "行号", "原行号"):
                value = int(value)
            record[key] = value
        if any(str(k).strip() for k, v in record.items() if not k.startswith("_") and v not in (None, "")):
            rows.append(record)
    return rows


def _find_header_matrix_simple(matrix: list[list[Any]]) -> tuple[Optional[int], dict[str, int]]:
    best_row: Optional[int] = None
    best_index: dict[str, int] = {}
    best_score = 0
    for rowx, values in enumerate(matrix[:12]):
        index = _build_header_index([value if value is not None else "" for value in values])
        if len(index) > best_score:
            best_score = len(index)
            best_row, best_index = rowx, index
    if best_score >= 1:
        return best_row, best_index
    return None, {}


def load_receipt_events(
    paths: str | os.PathLike[str] | Iterable[str],
    sheet_roles: Optional[dict[str, str]] = None,
) -> ReceiptSource:
    """加载一个或多个回执文件/目录/通配符，返回未去重的事件源。"""
    if isinstance(paths, (str, os.PathLike)):
        path_list = [os.fspath(paths)]
    else:
        path_list = list(paths)
    files = _iter_path_files(path_list)
    source = ReceiptSource(files=files)
    for path in files:
        lower = path.lower()
        try:
            if lower.endswith(".json"):
                raw_rows = _load_json_file(path)
            elif lower.endswith(".jsonl"):
                raw_rows = _load_jsonl_file(path)
            elif lower.endswith(".csv"):
                raw_rows = _load_csv_file(path)
            elif lower.endswith((".xls", ".xlsx")):
                raw_rows = _load_xls_file(path)
            else:
                source.parse_warnings.append(f"跳过不支持的回执文件类型：{path}")
                continue
        except Exception as exc:  # 单个坏文件不应吞掉整批凭据
            source.parse_warnings.append(f"回执文件读取失败 {path}: {type(exc).__name__}: {exc}")
            continue
        for row_index, raw in enumerate(raw_rows, start=1):
            try:
                source.events.append(
                    event_from_mapping(raw, source_file=path, source_row=row_index, sheet_roles=sheet_roles)
                )
            except Exception as exc:
                source.parse_warnings.append(f"{path} 第{row_index}行事件映射失败：{type(exc).__name__}: {exc}")
    return source
