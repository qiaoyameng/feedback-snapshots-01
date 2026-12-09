"""Domain model and shared parsing helpers for supplier weekly XLS reconciliation.

The scenario vocabulary is deliberately generic: suppliers submit legacy ``.xls``
weekly reports that carry signed coverage dates and page-segment boundaries.
The pipeline keys every fact by ``(supplier, service_day, edition)`` and keeps
cell coordinates on every record so that outgoing scopes and the audit trail
can be reconciled against the originals row by row.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xlrd.xldate import xldate_as_datetime

# ---------------------------------------------------------------------------
# Text / key normalisation
# ---------------------------------------------------------------------------

_STRIP_CHARS = " \t\r\n :：_-"


def norm_key(text: Any) -> str:
    """Normalise a header/label for alias matching (CJK kept, punctuation dropped)."""
    if text is None:
        return ""
    value = str(text).strip().lower()
    for char in _STRIP_CHARS + "（）()/、.．,，;；|【】[]「」『』":
        value = value.replace(char, "")
    return value


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


# ---------------------------------------------------------------------------
# Date handling
# ---------------------------------------------------------------------------

_DATE_YMD = re.compile(r"(\d{4})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})\s*日?")
_DATE_COMPACT = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_DATE_MDY = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")


def parse_date(value: Any, datemode: int | None = None) -> dt.date | None:
    """Parse a date from a cell value (text, Excel serial or date object)."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if datemode is not None and 1 <= float(value) <= 100000:
            try:
                converted = xldate_as_datetime(float(value), datemode)
                if 1990 <= converted.year <= 2100:
                    return converted.date()
            except Exception:
                return None
        return None
    text = cell_text(value)
    if not text:
        return None
    match = _DATE_YMD.search(text)
    if match:
        year, month, day = (int(group) for group in match.groups())
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None
    match = _DATE_COMPACT.match(text.replace("-", "").replace("/", ""))
    if match:
        try:
            return dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    match = _DATE_MDY.search(text)
    if match:
        month, day, year = (int(group) for group in match.groups())
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None
    return None


def find_dates(text: str) -> list[dt.date]:
    """Return every recognisable YMD date found in ``text`` (deduped, ordered)."""
    found: list[dt.date] = []
    for match in _DATE_YMD.finditer(text or ""):
        try:
            date_value = dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            continue
        if date_value not in found:
            found.append(date_value)
    return found


def expand_coverage_days(text: str) -> list[dt.date]:
    """Expand a coverage declaration such as ``2026-12-07至2026-12-08`` into days."""
    dates = find_dates(text)
    separator = re.search(r"(?:至|到|~|～|—|–|-\s*|-)", text or "")
    if len(dates) >= 2 and separator and dates[0] <= dates[1]:
        span = (dates[1] - dates[0]).days
        if 0 <= span <= 62:
            return [dates[0] + dt.timedelta(days=index) for index in range(span + 1)]
    return dates


# ---------------------------------------------------------------------------
# Transaction-number look-alikes (the tail-total trap)
# ---------------------------------------------------------------------------

_TXN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("txn_prefix", re.compile(r"(?i)(?:TXN|TRX|TRADE|TRANS|TX|REF|NO|ID)[-_:]?\d{6,}[A-Z0-9\-]*")),
    ("long_digits", re.compile(r"(?<!\d)\d{10,}(?!\d)")),
    ("letters_with_long_digits", re.compile(r"(?<![A-Z0-9])([A-Z]{2,})[-_]?\d{6,}(?:[-_][A-Z0-9]+)*")),
]


@dataclass(frozen=True)
class TxnLike:
    text: str
    pattern: str
    start: int
    end: int


def find_txn_like(value: Any) -> list[TxnLike]:
    """Find strings that *look like* transaction numbers in a cell.

    Overlapping matches are merged so that ``TXN-20261208-TAIL-0007`` is
    reported once with its strongest pattern rather than three overlapping hits.
    """
    text = cell_text(value)
    if not text:
        return []
    hits: list[TxnLike] = []
    for pattern_name, pattern in _TXN_PATTERNS:
        for match in pattern.finditer(text):
            hits.append(TxnLike(match.group(0), pattern_name, match.start(), match.end()))
    hits.sort(key=lambda item: (item.start, -(item.end - item.start)))
    merged: list[TxnLike] = []
    for hit in hits:
        if merged and hit.start < merged[-1].end:
            if hit.end > merged[-1].end:
                merged[-1] = TxnLike(merged[-1].text + hit.text[merged[-1].end - hit.start:],
                                     merged[-1].pattern, merged[-1].start, hit.end)
            continue
        merged.append(hit)
    return merged


# ---------------------------------------------------------------------------
# Header / metadata alias registries
# ---------------------------------------------------------------------------

FIELD_ALIASES: dict[str, list[str]] = {
    "record_id": [
        "记录号", "记录编号", "记录id", "单号", "单据号", "单据编号", "订单号", "订单编号",
        "交易号", "交易编号", "交易流水号", "流水号", "流水编号", "运单号", "清单号",
        "编号", "编码", "代码", "凭证号", "货物编号", "货品编号", "商品编号", "产品编号",
        "物料编号", "商品编码", "产品编码", "物料编码", "sku", "id", "recordid",
        "recordno", "recordcode", "code", "docno", "documentno", "orderno", "orderid",
        "order code", "txnno", "transactionid", "transactionno", "receiptno", "waybillno",
    ],
    "service_day": [
        "服务日", "服务日期", "服务时间", "业务日期", "业务日", "日期", "报送日期",
        "结算日", "送达日期", "到货日期", "配送日期", "统计日期", "报表日期", "记账日期",
        "date", "servicedate", "serviceday", "businessdate", "businessday", "service_date",
        "deliverydate",
    ],
    "region": [
        "区域", "地区", "片区", "战区", "大区", "仓区", "供货区域", "配送区域",
        "region", "area", "zone", "district", "territory",
    ],
    "item": [
        "品名", "货品", "商品", "物料", "产品", "项目", "货物名称", "商品名称", "产品名称",
        "名称", "货物", "item", "product", "goods", "material", "description", "name",
        "commodity", "productname",
    ],
    "quantity": ["数量", "件数", "计数", "个数", "发货数量", "收货数量", "qty", "quantity",
                 "count", "num", "pcs"],
    "amount": [
        "金额", "价款", "货款", "总额", "总金额", "金额元", "含税金额", "实收金额",
        "应收金额", "amount", "value", "totalamount", "total", "priceamount", "sum",
        "money", "totalprice",
    ],
    "unit_price": ["单价", "价格", "unitprice", "unitcost", "price"],
    "remark": ["备注", "说明", "附注", "备注说明", "remark", "note", "memo", "comments", "comment"],
    "op": ["操作", "变更类型", "变动类型", "变更", "处理方式", "op", "operation", "action",
           "changetype", "mutation"],
}

ALIAS_TO_FIELD: dict[str, str] = {
    norm_key(alias): field for field, aliases in FIELD_ALIASES.items() for alias in aliases
}

META_ALIASES: dict[str, list[str]] = {
    "supplier": ["供应方", "供应商", "供货方", "供应单位", "供货单位", "供方", "供应商名称",
                 "来源供应方", "厂家", "厂方", "supplier", "vendor", "provider"],
    "region": ["区域", "地区", "片区", "战区", "大区", "区域名称", "region", "area", "zone"],
    "edition": ["版次", "版本", "报表版次", "报告版次", "周报版次", "版号", "edition",
                "version", "revision", "rev"],
    "batch_id": ["批次", "批次号", "报批次", "报送批次", "上传批次", "批次编号", "batch",
                 "batchid", "batchno", "batchnumber", "uploadbatch"],
    "report_kind": ["报告类型", "报表类型", "报送类型", "文件类型", "类型", "报送方式", "kind",
                    "type", "reporttype", "doctype", "submissiontype"],
    "parent_edition": ["父版次", "母版次", "基于版次", "上一版", "原版次", "父版本",
                       "parentedition", "parentversion", "basedon", "parent"],
    "coverage_text": ["覆盖服务日", "覆盖日期", "覆盖范围", "服务日范围", "服务日期范围",
                      "覆盖周期", "统计区间", "报表期间", "服务区间", "coverage", "coveragedays",
                      "coverageperiod", "coveragerange"],
    "page_count": ["总页数", "页数", "页总数", "页面数", "pagecount", "totalpages", "pages"],
    "signer": ["签署人", "签收人", "签字人", "签名人", "签署", "签收", "签字", "签名", "签章",
               "盖章", "签字盖章", "确认人", "signatory", "signedby", "signer", "signed"],
    "signature": ["签署哈希", "签收哈希", "签名值", "签署值", "签字值", "签署摘要", "签收摘要",
                 "签名摘要", "摘要", "内容摘要", "文件摘要", "校验和", "校验值", "签名",
                 "digest", "signature", "checksum", "hash", "sha256", "sha1"],
    "received_at": ["报送时间", "上传时间", "接收时间", "报告时间", "提交时间", "receivedat",
                    "uploadedat", "submittedat"],
}

META_KEY_TO_CANONICAL: dict[str, str] = {
    norm_key(alias): key for key, aliases in META_ALIASES.items() for alias in aliases
}

TOTAL_LABELS = {
    norm_key(label)
    for label in [
        "合计", "总计", "小计", "尾部总计", "本页合计", "本页小计", "累计", "汇总",
        "total", "subtotal", "grandtotal", "grand total", "sum", "totals",
    ]
}

TOTAL_LABEL_RE = re.compile(r"^(尾部)?(本页)?(总|小|累计)?计$|^total$|^subtotal$|^grand\s*total$", re.I)

SEGMENT_MARKER_RE = re.compile(
    r"(?:第\s*(?P<cn_page>\d+)\s*页"
    r"|页段\s*[#]?\s*[Pp]?\s*(?P<seg_page>\d+)"
    r"|(?:PAGE|SEGMENT)\s*[#:]?\s*(?P<en_page>\d+)"
    r"|(?<![A-Za-z])[Pp](?P<p_page>\d+)(?![0-9]))",
    re.IGNORECASE,
)

SEGMENT_PAGE_COUNT_RE = re.compile(r"共\s*(?P<pages>\d+)\s*页")

BOUNDARY_RE = re.compile(
    r"(?:页段边界|边界|boundary|行范围|rows?)\s*[:：]?\s*(?:起始?行?\s*)?(?P<start>\d+)"
    r"\s*(?:\s*[-–~至到]\s*(?:结束?行?\s*)?(?P<end>\d+))?",
    re.IGNORECASE,
)

HEX_DIGEST_RE = re.compile(r"^[a-fA-F0-9]{32,128}$")

PLACEHOLDER_SIGNATURES = {"", "无", "未签", "未签署", "待定", "none", "n/a", "na", "null", "-", "—"}


TOTAL_LABEL_PREFIXES = ("尾部总计", "尾部合计", "本页总计", "本页合计", "本期总计", "本期合计",
                        "累计合计", "累计", "总计", "合计", "小计", "汇总",
                        "grandtotal", "subtotal", "total")


def is_total_label(text: Any) -> bool:
    normalized = norm_key(text)
    if normalized in TOTAL_LABELS:
        return True
    raw = cell_text(text).strip()
    if TOTAL_LABEL_RE.match(raw):
        return True
    # Tolerate annotated labels such as ``总计（元）`` or ``合计(数量)``.
    return any(normalized.startswith(norm_key(prefix)) for prefix in TOTAL_LABEL_PREFIXES)


def classify_report_kind(value: Any) -> str:
    text = cell_text(value).lower()
    if any(token in text for token in ["明细", "更新", "增量", "delta", "detail", "update", "amend"]):
        return "detail"
    if any(token in text for token in ["全量", "完整", "全份", "full", "complete", "weekly"]):
        return "full"
    return "unknown"


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


CANONICAL_FIELD_ORDER = [
    "record_id", "service_day", "region", "item", "quantity",
    "amount", "unit_price", "remark", "op",
]


def canonical_cell_text(value: Any) -> str:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return cell_text(value)


def canonical_grid_digest(grid_lines: list[str]) -> str:
    """SHA-256 over canonical record-grid lines joined by newlines."""
    return hashlib.sha256("\n".join(grid_lines).encode("utf-8")).hexdigest()


def canonical_record_digest(records: list[dict]) -> str:
    """Digest over canonical per-record field lines (shared by signer and reader)."""
    lines = ["|".join(canonical_cell_text(record.get(field)) for field in CANONICAL_FIELD_ORDER)
             for record in records]
    return canonical_grid_digest(lines)


def jsonable(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    return value
