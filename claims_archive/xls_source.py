"""读取原理赔 XLS：页签身份、原行号、金额与打印隐藏布局。

关键细节：xlrd 只有在 ``formatting_info=True`` 时才解析 ROW 记录里的
hidden 标志（见 xlrd/sheet.py 中 ``if not fmt_info: continue``），
因此“打印版被隐藏”的行必须通过 ``sheet.rowinfo_map[rowx].hidden``
读取，而不能只看可见单元格或 ``sheet.nrows``。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import xlrd

from .model import ClaimLine, RowLocator, normalize_amount, parse_business_time


COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "doc_name": ("单据名称", "理赔单名称", "理赔名称", "申请名称", "项目名称", "案件名称", "名称", "doc_name", "name"),
    "doc_no": ("单据编号", "单据号", "单据号码", "理赔编号", "赔案号", "报案号", "保单号", "编号", "单号", "doc_no", "doc_number", "no", "number"),
    "account": ("收款账号", "银行账号", "账号", "账户", "收款账户", "account", "bank_account"),
    "amount": ("理赔金额", "理赔金额(元)", "理赔金额（元）", "核定金额", "核定赔款", "赔款金额", "金额(元)", "金额（元）", "金额", "赔付金额", "amount", "claim_amount"),
    "signer": ("签批人", "审批人", "签字人", "签名人", "签批", "审批", "核准人", "signer", "approver"),
    "signed_at": ("签批时间", "签批日期", "审批时间", "审批日期", "签字时间", "生效时间", "签批生效时间", "signed_at", "approved_at"),
    "status": ("签批状态", "审批状态", "签字状态", "签批情况", "审批情况", "状态", "status"),
    "withdraw_at": ("撤回时间", "撤回生效时间", "撤回日期", "撤回事由时间", "withdraw_at", "withdrawn_at"),
    "reason": ("备注", "说明", "原因", "审批意见", "签批依据", "备注说明", "reason", "remark", "note"),
    "page": ("页", "页面", "页签", "所属页", "page", "sheet"),
    "row_number": ("行号", "原行号", "excel行号", "行", "row", "row_number"),
}


def _normalize_header(text: Any) -> str:
    value = str(text if text is not None else "")
    for ch in (" ", "　", "\n", "\r", "\t", "(", ")", "（", "）", ":", "：", "*", "#"):
        value = value.replace(ch, "")
    return value.lower()


def _build_header_index(header_values: list[Any]) -> dict[str, int]:
    normalized = [_normalize_header(v) for v in header_values]
    index: dict[str, int] = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            norm_alias = _normalize_header(alias)
            for colx, header in enumerate(normalized):
                if header and (header == norm_alias or norm_alias in header):
                    index.setdefault(field_name, colx)
                    break
            if field_name in index:
                break
    return index


def canonical_page_id(token: Any) -> tuple[str, str]:
    """把 甲/乙、甲页/乙页、jia/yi、A/B 等写法归一为 (page_id, role)。"""
    text = str(token if token is not None else "").strip()
    compact = text.replace(" ", "").lower()
    if "甲" in text or compact in ("jia", "a", "pagea") or compact.startswith("jia"):
        return "jia", "甲"
    if "乙" in text or compact in ("yi", "b", "pageb") or compact.startswith("yi"):
        return "yi", "乙"
    return (compact or text), ""


def resolve_page_identity(sheet_name: str, sheet_roles: Optional[dict[str, str]] = None) -> tuple[str, str]:
    """返回 (page_id, role)。显式映射优先，其次按页签名中的甲/乙判定。"""
    mapping = sheet_roles or {}
    if sheet_name in mapping:
        return canonical_page_id(mapping[sheet_name])
    return canonical_page_id(sheet_name)


@dataclass
class PageSnapshot:
    sheet_name: str
    page_id: str
    role: str
    header_rowx: int
    header_index: dict[str, int]
    hidden_rows: dict[int, bool]
    lines: list[ClaimLine] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet_name": self.sheet_name,
            "page_id": self.page_id,
            "role": self.role,
            "header_row": self.header_rowx + 1,
            "hidden_rows": {str(r + 1): hidden for r, hidden in sorted(self.hidden_rows.items())},
            "line_count": len(self.lines),
        }


@dataclass
class WorkbookSnapshot:
    path: str
    engine: str
    datemode: int
    pages: list[PageSnapshot]
    sheet_names: list[str]

    def page(self, page_id_or_name: str) -> Optional[PageSnapshot]:
        for page in self.pages:
            if page.page_id == page_id_or_name or page.sheet_name == page_id_or_name or page.role == page_id_or_name:
                return page
        return None

    def all_lines(self) -> list[ClaimLine]:
        return [line for page in self.pages for line in page.lines]

    def layout_map(self) -> dict[tuple[str, int], bool]:
        result: dict[tuple[str, int], bool] = {}
        for page in self.pages:
            for rowx, hidden in page.hidden_rows.items():
                result[(page.page_id, rowx + 1)] = hidden
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "engine": self.engine,
            "sheet_names": self.sheet_names,
            "pages": [page.to_dict() for page in self.pages],
        }


def _cell_datetime(cell: xlrd.sheet.Cell, datemode: int) -> Optional[datetime]:
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate.xldate_as_datetime(cell.value, datemode)
        except Exception:
            return parse_business_time(cell.value, datemode)
    return parse_business_time(cell.value, datemode)


def _read_xls(path: str, sheet_roles: Optional[dict[str, str]]) -> WorkbookSnapshot:
    workbook = xlrd.open_workbook(path, formatting_info=True, on_demand=False)
    pages: list[PageSnapshot] = []
    for sheet in workbook.sheets():
        page_id, role = resolve_page_identity(sheet.name, sheet_roles)
        hidden_rows: dict[int, bool] = {}
        for rowx, rowinfo in sheet.rowinfo_map.items():
            hidden_rows[rowx] = bool(getattr(rowinfo, "hidden", 0) or 0)
        header_rowx, header_index = _find_header(sheet)
        if header_rowx is None:
            header_rowx, header_index = 0, {}
        page = PageSnapshot(
            sheet_name=sheet.name,
            page_id=page_id,
            role=role,
            header_rowx=header_rowx,
            header_index=header_index,
            hidden_rows=hidden_rows,
        )
        page.lines = _extract_lines_xls(sheet, workbook.datemode, page, header_rowx, header_index)
        pages.append(page)
    return WorkbookSnapshot(path=os.path.abspath(path), engine="xlrd", datemode=workbook.datemode,
                            pages=pages, sheet_names=workbook.sheet_names())


def _find_header(sheet: xlrd.sheet.Sheet) -> tuple[Optional[int], dict[str, int]]:
    best_row: Optional[int] = None
    best_index: dict[str, int] = {}
    best_score = 0
    scan_limit = min(sheet.nrows, 12)
    for rowx in range(scan_limit):
        values = [sheet.cell_value(rowx, colx) for colx in range(sheet.ncols)]
        index = _build_header_index(values)
        score = len(index)
        if score > best_score:
            best_score = score
            best_row = rowx
            best_index = index
    if best_score >= 2 and {"doc_name", "doc_no"} & set(best_index):
        return best_row, best_index
    if best_score >= 2:
        return best_row, best_index
    return None, {}


def _row_text(sheet: xlrd.sheet.Sheet, rowx: int, colx: int, datemode: int) -> Any:
    if colx >= sheet.ncols:
        return None
    cell = sheet.cell(rowx, colx)
    if cell.ctype == xlrd.XL_CELL_DATE:
        return _cell_datetime(cell, datemode)
    if cell.ctype == xlrd.XL_CELL_EMPTY or cell.ctype == xlrd.XL_CELL_BLANK:
        return None
    return cell.value


def _extract_lines_xls(
    sheet: xlrd.sheet.Sheet,
    datemode: int,
    page: PageSnapshot,
    header_rowx: int,
    header_index: dict[str, int],
) -> list[ClaimLine]:
    lines: list[ClaimLine] = []
    for rowx in range(header_rowx + 1, sheet.nrows):
        def value(field: str) -> Any:
            colx = header_index.get(field)
            if colx is None:
                return None
            return _row_text(sheet, rowx, colx, datemode)

        doc_name = str(value("doc_name") or "").strip()
        doc_no = str(value("doc_no") or "").strip()
        if not doc_name and not doc_no:
            continue
        row_number = rowx + 1
        hidden = page.hidden_rows.get(rowx, False)
        signed_at = value("signed_at")
        if not isinstance(signed_at, datetime):
            signed_at = parse_business_time(signed_at, datemode)
        withdrawal_at = value("withdraw_at")
        if not isinstance(withdrawal_at, datetime):
            withdrawal_at = parse_business_time(withdrawal_at, datemode)
        status = str(value("status") or "").strip()
        reason = str(value("reason") or "").strip()
        signer = str(value("signer") or "").strip()
        account = str(value("account") or "").strip()
        amount = normalize_amount(value("amount"))
        seal_state = _classify_baseline_state(status, reason, withdrawal_at)
        basis_parts = [part for part in (signer, signed_at.isoformat(sep=" ") if signed_at else "", status) if part]
        line = ClaimLine(
            locator=RowLocator(sheet_name=sheet.name, row_number=row_number, page_id=page.page_id),
            doc_name=doc_name,
            doc_no=doc_no,
            account=account,
            amount=amount,
            signer=signer,
            xls_status=status,
            signed_at=signed_at,
            hidden_at_read=hidden,
            hidden_at_seal=hidden,
            seal_state=seal_state,
            seal_basis=" / ".join(basis_parts),
            withdrawal_at=withdrawal_at,
            withdrawal_reason=reason,
            extra={"row_hidden_flag": int(bool(hidden))},
        )
        lines.append(line)
    return lines


def _classify_baseline_state(status: str, reason: str, withdrawal_at: Optional[datetime]) -> str:
    text = f"{status} {reason}"
    if "撤回" in text or "撤销" in text or "withdraw" in text.lower():
        return "withdrawn"
    if any(token in text for token in ("有效", "已签", "已批", "通过", "核准", "生效", "approved", "valid")):
        return "effective"
    if withdrawal_at is not None:
        return "withdrawn"
    return "unsigned"


def _read_xlsx(path: str, sheet_roles: Optional[dict[str, str]]) -> WorkbookSnapshot:
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("读取 .xlsx 需要 openpyxl；请改用 .xls 原档或安装 openpyxl") from exc
    workbook = openpyxl.load_workbook(path, data_only=True)
    pages: list[PageSnapshot] = []
    for worksheet in workbook.worksheets:
        page_id, role = resolve_page_identity(worksheet.title, sheet_roles)
        hidden_rows: dict[int, bool] = {}
        for row_index, dimension in worksheet.row_dimensions.items():
            if dimension.hidden:
                hidden_rows[int(row_index) - 1] = True
        values_matrix = [[cell.value for cell in row] for row in worksheet.iter_rows()]
        header_rowx, header_index = _find_header_matrix(values_matrix)
        page = PageSnapshot(
            sheet_name=worksheet.title,
            page_id=page_id,
            role=role,
            header_rowx=header_rowx if header_rowx is not None else 0,
            header_index=header_index,
            hidden_rows=hidden_rows,
        )
        page.lines = _extract_lines_matrix(values_matrix, page, header_rowx if header_rowx is not None else 0, header_index)
        pages.append(page)
    return WorkbookSnapshot(path=os.path.abspath(path), engine="openpyxl", datemode=0,
                            pages=pages, sheet_names=workbook.sheetnames)


def _find_header_matrix(matrix: list[list[Any]]) -> tuple[Optional[int], dict[str, int]]:
    best_row: Optional[int] = None
    best_index: dict[str, int] = {}
    best_score = 0
    for rowx, values in enumerate(matrix[:12]):
        index = _build_header_index([value if value is not None else "" for value in values])
        if len(index) > best_score:
            best_score = len(index)
            best_row, best_index = rowx, index
    if best_score >= 2 and {"doc_name", "doc_no"} & set(best_index):
        return best_row, best_index
    return (best_row, best_index) if best_score >= 2 else (None, {})


def _extract_lines_matrix(matrix: list[list[Any]], page: PageSnapshot, header_rowx: int,
                          header_index: dict[str, int]) -> list[ClaimLine]:
    lines: list[ClaimLine] = []
    for rowx in range(header_rowx + 1, len(matrix)):
        row = matrix[rowx]

        def value(field: str) -> Any:
            colx = header_index.get(field)
            if colx is None or colx >= len(row):
                return None
            return row[colx]

        doc_name = str(value("doc_name") or "").strip()
        doc_no = str(value("doc_no") or "").strip()
        if not doc_name and not doc_no:
            continue
        signed_at = parse_business_time(value("signed_at"))
        withdrawal_at = parse_business_time(value("withdraw_at"))
        status = str(value("status") or "").strip()
        reason = str(value("reason") or "").strip()
        hidden = page.hidden_rows.get(rowx, False)
        lines.append(
            ClaimLine(
                locator=RowLocator(sheet_name=page.sheet_name, row_number=rowx + 1, page_id=page.page_id),
                doc_name=doc_name,
                doc_no=doc_no,
                account=str(value("account") or "").strip(),
                amount=normalize_amount(value("amount")),
                signer=str(value("signer") or "").strip(),
                xls_status=status,
                signed_at=signed_at,
                hidden_at_read=hidden,
                hidden_at_seal=hidden,
                seal_state=_classify_baseline_state(status, reason, withdrawal_at),
                seal_basis=" / ".join(p for p in (str(value("signer") or ""), signed_at.isoformat(sep=" ") if signed_at else "", status) if p),
                withdrawal_at=withdrawal_at,
                withdrawal_reason=reason,
            )
        )
    return lines


def read_claims_workbook(path: str, sheet_roles: Optional[dict[str, str]] = None) -> WorkbookSnapshot:
    """读取理赔工作簿，自动按扩展名选择 xlrd(.xls) 或 openpyxl(.xlsx)。"""
    if not path or not os.path.exists(path):
        raise FileNotFoundError(f"找不到原 XLS：{path}")
    lower = path.lower()
    if lower.endswith(".xlsx") or lower.endswith(".xlsm"):
        return _read_xlsx(path, sheet_roles)
    return _read_xls(path, sheet_roles)
