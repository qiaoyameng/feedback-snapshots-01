"""质检日报领域包。

规则要点：
- 同一登记号的补测签订后更新原记录，签退记录不产生有效样本。
- 同一来件在多站重复入片只保留真实原号码，按一个样本计。
- 型号有效样本达到门槛才可独列，否则归入系列剩余组。
- 报表按版次签发，分组资格与返修值在同一版次内一起冻结。
"""

from .records import Measurement, RecheckLedger, ReviewStatus, consolidate
from .report import (
    RESIDUAL_MODEL,
    DailyReport,
    GroupKey,
    GroupStats,
    compute_report,
)
from .scheduler import QcReportScheduler, RunReceipt

__all__ = [
    "Measurement",
    "RecheckLedger",
    "ReviewStatus",
    "consolidate",
    "RESIDUAL_MODEL",
    "DailyReport",
    "GroupKey",
    "GroupStats",
    "compute_report",
    "QcReportScheduler",
    "RunReceipt",
]
