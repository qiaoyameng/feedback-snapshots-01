"""测试日报领域模型与归一化工具。

模型只描述汇报过程中的事实与结论，不依赖网络或 python-gitlab，
因此对账逻辑可以在纯夹具数据上完整测试。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

CASE_STATUSES = ("success", "failed", "skipped", "error")

_PLATFORM_ALIASES = {
    "linux": "linux",
    "linux-x64": "linux",
    "linux-amd64": "linux",
    "ubuntu": "linux",
    "debian": "linux",
    "centos": "linux",
    "windows": "windows",
    "windows-x64": "windows",
    "windows-amd64": "windows",
    "win": "windows",
    "win32": "windows",
    "macos": "macos",
    "darwin": "macos",
    "mac": "macos",
}

# 平台栏结论 / 逻辑运行状态
STATE_ADOPTED = "adopted"
STATE_AWAITING_COMPLETION = "awaiting_completion"
STATE_NO_ARTIFACTS = "no_artifacts"
STATE_CHAIN_CONFLICT = "chain_conflict"

PLATFORM_PASSED = "passed"
PLATFORM_FAILED = "failed"
PLATFORM_PENDING = "pending"
PLATFORM_EMPTY = "empty"

# 执行在替代链中的处置
DISPOSITION_ADOPTED = "adopted"
DISPOSITION_HEAD_INCOMPLETE = "head_incomplete"
DISPOSITION_SUPERSEDED = "superseded_history"
DISPOSITION_UNINDEXED = "unindexed"


def normalize_platform(value: Any) -> str:
    """把索引里各种平台写法归一化为标准名（兼容版本号/发行版后缀）。"""
    if value is None:
        return "unknown"
    key = str(value).strip().lower().replace("_", "-").replace(" ", "-")
    if key in _PLATFORM_ALIASES:
        return _PLATFORM_ALIASES[key]
    if "windows" in key or key.startswith("win"):
        return "windows"
    if "macos" in key or "darwin" in key or key.startswith("mac"):
        return "macos"
    if "linux" in key or key.startswith(
        (
            "ubuntu",
            "debian",
            "centos",
            "fedora",
            "rhel",
            "alpine",
            "arch",
            "suse",
            "opensuse",
        )
    ):
        return "linux"
    return key


def normalize_status(value: Any) -> str:
    if value is None:
        return "unknown"
    status = str(value).strip().lower()
    if status in ("passed", "pass", "ok", "successful"):
        return "success"
    if status in ("failure", "fail"):
        return "failed"
    return status


@dataclass
class CaseCounts:
    """一组用例的计数，只统计被采纳、可计入平台的明细。"""

    total: int = 0
    success: int = 0
    failed: int = 0
    skipped: int = 0
    error: int = 0

    def add(self, status: Optional[str]) -> None:
        self.total += 1
        normalized = normalize_status(status)
        if normalized in ("success",):
            self.success += 1
        elif normalized == "failed":
            self.failed += 1
        elif normalized == "skipped":
            self.skipped += 1
        elif normalized == "error":
            self.error += 1
        else:
            # 未知状态计入总数但不归类，避免静默丢条目。
            self.error += 1

    def merge(self, other: "CaseCounts") -> None:
        self.total += other.total
        self.success += other.success
        self.failed += other.failed
        self.skipped += other.skipped
        self.error += other.error

    @property
    def verdict(self) -> str:
        if self.failed or self.error:
            return PLATFORM_FAILED
        if self.total == 0:
            return PLATFORM_EMPTY
        return PLATFORM_PASSED

    def to_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "success": self.success,
            "failed": self.failed,
            "skipped": self.skipped,
            "error": self.error,
        }


@dataclass
class CaseRecord:
    """单条用例明细（GitLab test_report 的 test_cases 形状）。"""

    suite_name: str
    name: str
    status: str = "success"
    classname: Optional[str] = None
    execution_time: Optional[float] = None
    system_output: Optional[str] = None
    stack_trace: Optional[str] = None
    job_id: Optional[int] = None
    source: str = "job_archive"

    def identity(self) -> tuple[str, str, str]:
        return (self.suite_name, self.classname or "", self.name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_name": self.suite_name,
            "name": self.name,
            "status": self.status,
            "classname": self.classname,
            "execution_time": self.execution_time,
            "job_id": self.job_id,
            "source": self.source,
        }


@dataclass
class SuiteRecord:
    name: str
    cases: list[CaseRecord] = field(default_factory=list)
    total_time: Optional[float] = None

    def counts(self) -> CaseCounts:
        counts = CaseCounts()
        for case in self.cases:
            counts.add(case.status)
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "total_time": self.total_time,
            "counts": self.counts().to_dict(),
            "cases": [case.to_dict() for case in self.cases],
        }


@dataclass
class ArtifactIndexEntry:
    """制品索引中的一条：某个 job 归档对应的平台、逻辑运行与替代关系。"""

    job_id: int
    platform: str
    logical_run: str
    replaces: Optional[int] = None
    expected_parts: list[str] = field(default_factory=list)
    version: Optional[str] = None
    note: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "platform": self.platform,
            "logical_run": self.logical_run,
            "replaces": self.replaces,
            "expected_parts": list(self.expected_parts),
            "version": self.version,
            "note": self.note,
        }


@dataclass
class ExecutionRecord:
    """一次 job 执行的归档明细（同一 job 只保留最新版本，投递日志另存）。"""

    job_id: int
    platform: str
    logical_run: str
    replaces: Optional[int]
    version: str
    complete: bool
    received_seq: int
    suites: list[SuiteRecord] = field(default_factory=list)
    job_status: Optional[str] = None
    fingerprint: str = ""
    delivery_count: int = 1
    present_parts: list[str] = field(default_factory=list)

    def counts(self) -> CaseCounts:
        counts = CaseCounts()
        for suite in self.suites:
            counts.merge(suite.counts())
        return counts

    @property
    def verdict(self) -> str:
        return self.counts().verdict

    def case_identities(self) -> set[tuple[str, str, str]]:
        return {case.identity() for suite in self.suites for case in suite.cases}

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "platform": self.platform,
            "logical_run": self.logical_run,
            "replaces": self.replaces,
            "version": self.version,
            "complete": self.complete,
            "received_seq": self.received_seq,
            "job_status": self.job_status,
            "verdict": self.verdict,
            "counts": self.counts().to_dict(),
            "present_parts": list(self.present_parts),
            "delivery_count": self.delivery_count,
            "suites": [suite.to_dict() for suite in self.suites],
        }


@dataclass
class PendingItem:
    """待核条目：缺少明确 job 归属或索引无法归因的明细。"""

    kind: str
    reason: str
    suite_name: Optional[str] = None
    case_name: Optional[str] = None
    status: Optional[str] = None
    classname: Optional[str] = None
    job_id: Optional[int] = None
    raw: dict[str, Any] = field(default_factory=dict)
    name_match_candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "suite_name": self.suite_name,
            "case_name": self.case_name,
            "status": self.status,
            "classname": self.classname,
            "job_id": self.job_id,
            "name_match_candidates": self.name_match_candidates,
            "raw": self.raw,
        }


@dataclass
class IngestResult:
    accepted: bool
    duplicate: bool = False
    job_id: Optional[int] = None
    version: Optional[str] = None
    reason: Optional[str] = None
    delivery_seq: int = 0


@dataclass
class SummarySnapshot:
    """一次 ``test_report_summary`` 发布的原样快照；sequence 为摘要发布序号（1 起）。"""

    sequence: int
    payload: dict[str, Any]
    published_at: Optional[str] = None
    source: str = "test_report_summary"

    def total(self) -> dict[str, Any]:
        total = self.payload.get("total") or {}
        return {
            "time": total.get("time"),
            "count": total.get("count"),
            "success": total.get("success"),
            "failed": total.get("failed"),
            "skipped": total.get("skipped"),
            "error": total.get("error"),
            "suite_error": total.get("suite_error"),
        }

    def suites(self) -> list[dict[str, Any]]:
        return list(self.payload.get("test_suites") or [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "published_at": self.published_at,
            "source": self.source,
            "total": self.total(),
            "test_suites": self.suites(),
        }


@dataclass
class AdoptedExecution:
    """平台栏中某个逻辑运行当前采纳的执行结论。"""

    job_id: int
    platform: str
    logical_run: str
    version: str
    complete: bool
    job_status: Optional[str]
    counts: CaseCounts
    suite_names: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "platform": self.platform,
            "logical_run": self.logical_run,
            "version": self.version,
            "complete": self.complete,
            "job_status": self.job_status,
            "counts": self.counts.to_dict(),
            "suite_names": list(self.suite_names),
            "verdict": self.counts.verdict,
        }


@dataclass
class LogicalRunReport:
    """一个 ``(平台, 逻辑运行)`` 替代链的采纳结论。"""

    platform: str
    logical_run: str
    state: str
    head_job_id: Optional[int]
    chain_job_ids: list[int] = field(default_factory=list)
    adopted: Optional[AdoptedExecution] = None
    last_complete_job_id: Optional[int] = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "logical_run": self.logical_run,
            "state": self.state,
            "head_job_id": self.head_job_id,
            "chain_job_ids": list(self.chain_job_ids),
            "last_complete_job_id": self.last_complete_job_id,
            "reason": self.reason,
            "adopted": self.adopted.to_dict() if self.adopted else None,
        }


@dataclass
class PlatformColumn:
    """日报平台栏的一行（按平台汇总其下各逻辑运行的采纳结果）。"""

    platform: str
    state: str
    counts: CaseCounts
    runs: list[LogicalRunReport] = field(default_factory=list)
    adopted_job_ids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "state": self.state,
            "counts": self.counts.to_dict(),
            "adopted_job_ids": list(self.adopted_job_ids),
            "runs": [run.to_dict() for run in self.runs],
        }


@dataclass
class ReconciliationCheck:
    """平台采纳结果与最新摘要（自有口径）的核对结果。"""

    aligned: bool
    summary_sequence: Optional[int]
    items: list[dict[str, Any]] = field(default_factory=list)
    adopted_job_ids: list[int] = field(default_factory=list)
    summary_build_ids: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "aligned": self.aligned,
            "summary_sequence": self.summary_sequence,
            "items": self.items,
            "adopted_job_ids": list(self.adopted_job_ids),
            "summary_build_ids": list(self.summary_build_ids),
            "notes": list(self.notes),
        }


@dataclass
class DailyReport:
    """测试日报的完整结构化结果。"""

    pipeline_id: Optional[str]
    generated_at: Optional[str]
    summary_snapshots: list[SummarySnapshot] = field(default_factory=list)
    platforms: dict[str, PlatformColumn] = field(default_factory=dict)
    executions: list[ExecutionRecord] = field(default_factory=list)
    dispositions: dict[int, str] = field(default_factory=dict)
    pending: list[PendingItem] = field(default_factory=list)
    reconciliation: Optional[ReconciliationCheck] = None
    warnings: list[str] = field(default_factory=list)

    def platform(self, name: str) -> Optional[PlatformColumn]:
        return self.platforms.get(normalize_platform(name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "pipeline_id": self.pipeline_id,
            "generated_at": self.generated_at,
            "summary_snapshots": [
                snapshot.to_dict() for snapshot in self.summary_snapshots
            ],
            "platforms": {
                key: column.to_dict() for key, column in self.platforms.items()
            },
            "executions": [execution.to_dict() for execution in self.executions],
            "dispositions": {
                str(job_id): disposition
                for job_id, disposition in self.dispositions.items()
            },
            "pending_verification": [item.to_dict() for item in self.pending],
            "reconciliation": self.reconciliation.to_dict()
            if self.reconciliation
            else None,
            "warnings": list(self.warnings),
        }
