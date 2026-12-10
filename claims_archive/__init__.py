"""理赔 XLS 封存账 / 补发账双账重建引擎。

本包只依赖标准库与仓库内的 xlrd，负责把“原理赔 XLS（含打印隐藏布局）”
与“回执凭据事件流”重放为两份可重开、可逐条对账的真实账册：

* 封存账（sealed ledger）：冻结在封存业务时点，只使用封存截止前实际收到的
  凭据，保持原页/原行归属与当时的签字依据；
* 补发账（supplement ledger）：纳入本次有效补签与后续生效/撤回曲线，
  每条记录都带原页、原 Excel 行号定位，并对同一补签的重发保持幂等。

归档排序一律使用签批真正生效的业务时点（effective_at），收件时间
（received_at）只用于封存账的凭据截止过滤。
"""

from .model import (
    EventKind,
    ReceiptEvent,
    ClaimLine,
    RowLocator,
    PageRef,
    LedgerRow,
    Ledger,
    BalanceBridgeRow,
    ImpactItem,
    BuildResult,
    parse_business_time,
    canonical_event_key,
)
from .xls_source import read_claims_workbook, WorkbookSnapshot
from .receipts import load_receipt_events, ReceiptSource
from .engine import ArchiveBuilder, build_ledgers

__all__ = [
    "EventKind",
    "ReceiptEvent",
    "ClaimLine",
    "RowLocator",
    "PageRef",
    "LedgerRow",
    "Ledger",
    "BalanceBridgeRow",
    "ImpactItem",
    "BuildResult",
    "parse_business_time",
    "canonical_event_key",
    "read_claims_workbook",
    "WorkbookSnapshot",
    "load_receipt_events",
    "ReceiptSource",
    "ArchiveBuilder",
    "build_ledgers",
]

__version__ = "1.0.0"
