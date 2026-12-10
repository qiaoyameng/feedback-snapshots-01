"""领域模型、时间解析与幂等键。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, date
from enum import Enum
from typing import Any, Optional


class EventKind(str, Enum):
    """回执事件类型（业务语义）。"""

    APPROVE = "approve"            # 初始签批 / 有效签
    SUPPLEMENT = "supplement"      # 补签（含追溯到封存日前的补签）
    WITHDRAW = "withdraw"          # 审批撤回
    LAYOUT = "layout_adjust"       # 两页打印隐藏布局调整
    CONFIRM = "receipt_confirm"    # 收件确认
    NOTE = "note"

    @classmethod
    def normalize(cls, value: Any) -> "EventKind":
        if isinstance(value, EventKind):
            return value
        text = str(value or "").strip().lower()
        alias = {
            "approve": cls.APPROVE,
            "approval": cls.APPROVE,
            "sign": cls.APPROVE,
            "signed": cls.APPROVE,
            "签批": cls.APPROVE,
            "签字": cls.APPROVE,
            "签名": cls.APPROVE,
            "审批": cls.APPROVE,
            "批准": cls.APPROVE,
            "有效签": cls.APPROVE,
            "supplement": cls.SUPPLEMENT,
            "supplementary": cls.SUPPLEMENT,
            "resign": cls.SUPPLEMENT,
            "re-sign": cls.SUPPLEMENT,
            "补签": cls.SUPPLEMENT,
            "补充签批": cls.SUPPLEMENT,
            "补批": cls.SUPPLEMENT,
            "withdraw": cls.WITHDRAW,
            "withdrawal": cls.WITHDRAW,
            "revoke": cls.WITHDRAW,
            "撤回": cls.WITHDRAW,
            "撤销": cls.WITHDRAW,
            "撤回审批": cls.WITHDRAW,
            "layout": cls.LAYOUT,
            "layout_adjust": cls.LAYOUT,
            "hidden": cls.LAYOUT,
            "hide": cls.LAYOUT,
            "print_layout": cls.LAYOUT,
            "布局": cls.LAYOUT,
            "打印布局": cls.LAYOUT,
            "隐藏布局": cls.LAYOUT,
            "布局调整": cls.LAYOUT,
            "confirm": cls.CONFIRM,
            "confirmation": cls.CONFIRM,
            "receipt_confirm": cls.CONFIRM,
            "收件确认": cls.CONFIRM,
            "确认收件": cls.CONFIRM,
            "收件": cls.CONFIRM,
            "note": cls.NOTE,
            "备注": cls.NOTE,
        }
        if text in alias:
            return alias[text]
        for key, kind in alias.items():
            if key and key in text:
                return kind
        return cls.NOTE


class LedgerName(str, Enum):
    SEALED = "封存账"
    SUPPLEMENT = "补发账"


def parse_business_time(value: Any, datemode: int = 0) -> Optional[datetime]:
    """把多种时间表示解析为朴素 datetime（业务时点按本地日历比较）。

    支持 datetime/date、ISO 字符串、``YYYY-MM-DD HH:MM[:SS]``、
    ``YYYY/MM/DD ...``、中文日期以及 Excel 序列日期（配合 xlrd datemode）。
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if 20000 < number < 80000:  # 合理的 Excel 序列日期区间
            try:
                from xlrd.xldate import xldate_as_datetime

                return xldate_as_datetime(number, datemode)
            except Exception:
                pass
        return datetime.fromtimestamp(number)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return parse_business_time(float(text), datemode)
    text = text.replace("T", " ").replace("Z", "").replace("年", "-").replace("月", "-").replace("日", " ")
    text = text.replace("/", "-").strip()
    text = re.sub(r"\s+", " ", text)
    patterns = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y-%m-%d %H:%M:%S.%f",
    )
    for pattern in patterns:
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    match = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ ](\d{1,2}):(\d{2})(?::(\d{2}))?)?", text)
    if match:
        year, month, day = (int(match.group(i)) for i in range(1, 4))
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
        return datetime(year, month, day, hour, minute, second)
    return None


def normalize_amount(value: Any) -> float:
    """解析金额：去掉千分位、货币符号与空白；无法解析返回 0.0。"""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value), 2)
    text = str(value).strip()
    text = text.replace(",", "").replace("，", "")
    text = re.sub(r"[^\d\.\-]", "", text)
    if text in ("", "-", ".", "-."):
        return 0.0
    try:
        return round(float(text), 2)
    except ValueError:
        return 0.0


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def canonical_event_key(event: "ReceiptEvent") -> str:
    """同一补签重发的业务幂等键。

    优先使用回执自带的稳定事件号；否则用“页+原行+单据号+事件类型+
    业务生效时点+金额+签批人”的规范化指纹。收件时间属于信封属性，
    不参与业务去重，因此同一补签换了回执信封重发仍只算一条。
    """
    if event.event_id:
        return f"id:{event.event_id}"
    identity = {
        "kind": event.kind.value,
        "page_id": event.page_id,
        "sheet_name": event.sheet_name,
        "row_number": event.row_number,
        "doc_no": event.doc_no,
        "doc_name": event.doc_name,
        "effective_at": event.effective_at.isoformat() if event.effective_at else "",
        "amount": event.amount,
        "signer": event.signer,
        "reason": event.reason,
    }
    digest = hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest()[:16]
    return f"biz:{digest}"


@dataclass(frozen=True)
class PageRef:
    """页面身份：规范化页标识 + XLS 中真实页签名称。"""

    page_id: str
    sheet_name: str
    role: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RowLocator:
    """原页 + 1 基 Excel 行号定位，跨布局调整保持稳定。"""

    sheet_name: str
    row_number: int
    page_id: str = ""

    @property
    def locator(self) -> str:
        return f"{self.sheet_name}!第{self.row_number}行"

    def key(self) -> tuple[str, int]:
        return (self.page_id or self.sheet_name, int(self.row_number))

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "sheet_name": self.sheet_name,
            "row_number": self.row_number,
            "locator": self.locator,
        }


@dataclass
class ClaimLine:
    """XLS 中的一条理赔行（主数据 + 当时布局 + 底稿签批依据）。"""

    locator: RowLocator
    doc_name: str = ""
    doc_no: str = ""
    account: str = ""
    amount: float = 0.0
    signer: str = ""
    xls_status: str = ""
    signed_at: Optional[datetime] = None
    hidden_at_read: Optional[bool] = None
    hidden_at_seal: Optional[bool] = None
    seal_basis: str = ""
    seal_state: str = ""
    withdrawal_at: Optional[datetime] = None
    withdrawal_reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def identity_key(self) -> tuple[str, int]:
        return self.locator.key()

    def to_dict(self) -> dict[str, Any]:
        return {
            "locator": self.locator.to_dict(),
            "doc_name": self.doc_name,
            "doc_no": self.doc_no,
            "account": self.account,
            "amount": self.amount,
            "signer": self.signer,
            "xls_status": self.xls_status,
            "signed_at": self.signed_at.isoformat() if self.signed_at else None,
            "hidden_at_read": self.hidden_at_read,
            "hidden_at_seal": self.hidden_at_seal,
            "seal_state": self.seal_state,
            "seal_basis": self.seal_basis,
            "withdrawal_at": self.withdrawal_at.isoformat() if self.withdrawal_at else None,
            "withdrawal_reason": self.withdrawal_reason,
            "extra": self.extra,
        }


@dataclass
class ReceiptEvent:
    """一条回执凭据事件（两个时间轴：收件 received_at / 生效 effective_at）。"""

    kind: EventKind
    received_at: datetime
    effective_at: datetime
    page_id: str = ""
    sheet_name: str = ""
    row_number: Optional[int] = None
    doc_name: str = ""
    doc_no: str = ""
    account: str = ""
    amount: Optional[float] = None
    signer: str = ""
    reason: str = ""
    receipt_no: str = ""
    event_id: str = ""
    amount_mode: str = "delta"   # delta=带符号变动；add=追加金额成分；set=整行金额
    source_file: str = ""
    source_row: Optional[int] = None
    raw: dict[str, Any] = field(default_factory=dict)
    dedup_key: str = ""

    def __post_init__(self) -> None:
        if not self.dedup_key:
            self.dedup_key = canonical_event_key(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "dedup_key": self.dedup_key,
            "kind": self.kind.value,
            "received_at": self.received_at.isoformat(),
            "effective_at": self.effective_at.isoformat(),
            "page_id": self.page_id,
            "sheet_name": self.sheet_name,
            "row_number": self.row_number,
            "doc_name": self.doc_name,
            "doc_no": self.doc_no,
            "account": self.account,
            "amount": self.amount,
            "amount_mode": self.amount_mode,
            "signer": self.signer,
            "reason": self.reason,
            "receipt_no": self.receipt_no,
            "source_file": self.source_file,
            "source_row": self.source_row,
        }


@dataclass
class LedgerRow:
    """账册中的一行（封存账/补发账共用结构，便于切换与对账）。"""

    ledger: str
    page_id: str
    sheet_name: str
    row_number: int
    locator: str
    doc_name: str
    doc_no: str
    account: str
    amount: float
    state: str                 # effective / withdrawn / pending / removed / zero_withdrawn ...
    hidden_at_seal: Optional[bool]
    hidden_current: Optional[bool]
    basis: str = ""           # 当时签字依据 / 纳入依据（回执号、签批人、生效时点）
    events: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass
class Ledger:
    name: str
    as_of: datetime
    cutoff_received_at: Optional[datetime]
    rows: list[LedgerRow]
    totals_by_page: dict[str, float] = field(default_factory=dict)
    total_amount: float = 0.0
    source_files: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "as_of": self.as_of.isoformat(),
            "cutoff_received_at": self.cutoff_received_at.isoformat() if self.cutoff_received_at else None,
            "total_amount": round(self.total_amount, 2),
            "totals_by_page": {k: round(v, 2) for k, v in self.totals_by_page.items()},
            "source_files": self.source_files,
            "notes": self.notes,
            "rows": [row.to_dict() for row in self.rows],
        }


@dataclass
class BalanceBridgeRow:
    """两期余额逐条解释的桥接行。"""

    page_id: str
    sheet_name: str
    row_number: int
    locator: str
    doc_no: str
    doc_name: str
    stage: str                # sealed / recomputed_seal / supplement_batch / supplement_current
    amount: float
    delta_from_prev: float
    explanation: str
    event_keys: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ImpactItem:
    """影响清单条目：只记录真正改动账册的业务时点。"""

    seq: int
    page_id: str
    sheet_name: str
    row_number: int
    locator: str
    doc_no: str
    business_time: datetime
    change_type: str
    amount_delta: float
    before_amount: float
    after_amount: float
    receipt_no: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["business_time"] = self.business_time.isoformat()
        return data


@dataclass
class PageInvariant:
    page_id: str
    sheet_name: str
    account: str
    confirmed_receipt_count: int
    ledger_present: bool
    unchanged_by_corrections: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass
class BuildResult:
    sealed: Ledger
    supplement: Ledger
    bridge: list[BalanceBridgeRow]
    impact: list[ImpactItem]
    invariants: list[PageInvariant]
    curve: list[dict[str, Any]]
    ingestion: dict[str, Any]
    recomputed_seal_totals: dict[str, float]
    recomputed_seal_total: float
    supplement_batch: Optional[Ledger] = None
    validation: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sealed": self.sealed.to_dict(),
            "supplement": self.supplement.to_dict(),
            "supplement_batch": self.supplement_batch.to_dict() if self.supplement_batch else None,
            "bridge": [row.to_dict() for row in self.bridge],
            "impact": [item.to_dict() for item in self.impact],
            "invariants": [item.to_dict() for item in self.invariants],
            "curve": self.curve,
            "ingestion": self.ingestion,
            "recomputed_seal_totals": {k: round(v, 2) for k, v in self.recomputed_seal_totals.items()},
            "recomputed_seal_total": round(self.recomputed_seal_total, 2),
            "validation": self.validation,
        }
