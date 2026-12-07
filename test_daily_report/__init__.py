"""测试日报汇报过程。

把同一 pipeline 的 ``test_report_summary`` / ``test_report`` 与按 job ID
归档的制品索引汇合，生成面向测试日报的平台栏、执行历史、待核明细与摘要核对。

核心口径（见任务说明）：

* 摘要（``test_report_summary``）是 GitLab 发布的时点快照，保留自己的口径，
  可以先于明细对账发布，本包绝不重算或改写摘要数字。
* 只有通过制品索引明确归到某次 job 执行的明细才能计入平台栏。
* 只有套件名 + 用例名、没有 job 归属的条目一律进入 ``待核``，按同名提示
  但绝不自动归因、绝不计入平台。
* 平台栏按 ``(平台, 逻辑运行)`` 的替代链，采纳当前应采纳且制品齐件的执行；
  新执行制品半份时该逻辑运行标记为 ``待齐``，旧执行只保留在历史中。
* 同一执行同版制品重复投递幂等；被替代 job 的迟到完整制品只更新历史，
  不改变平台采纳结果。
"""

from .index import ArtifactIndex, load_index
from .ingest import ReportStore
from .model import (
    AdoptedExecution,
    ArtifactIndexEntry,
    CaseCounts,
    CaseRecord,
    DailyReport,
    ExecutionRecord,
    IngestResult,
    LogicalRunReport,
    PendingItem,
    PlatformColumn,
    ReconciliationCheck,
    SummarySnapshot,
    normalize_platform,
)
from .reconcile import build_daily_report
from .render import render_markdown, report_to_dict

__all__ = [
    "AdoptedExecution",
    "ArtifactIndex",
    "ArtifactIndexEntry",
    "CaseCounts",
    "CaseRecord",
    "DailyReport",
    "ExecutionRecord",
    "IngestResult",
    "LogicalRunReport",
    "PendingItem",
    "PlatformColumn",
    "ReconciliationCheck",
    "ReportStore",
    "SummarySnapshot",
    "build_daily_report",
    "load_index",
    "normalize_platform",
    "render_markdown",
    "report_to_dict",
]

__version__ = "1.0.0"
