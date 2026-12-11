"""交接记录的只读视图模型。

底层真相是 ``events.jsonl`` 的追加事件流（见 :mod:`ledger`）；这里的
视图由事件重放聚合而成，因此「换取结果顺序或重开查报」后得到的
区别完全一致。
"""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class ArtifactView:
    """一份真实落盘的日报成品。"""

    artifact_id: str
    run_id: str
    issue_no: str
    logical_date: str
    batch_name: str
    batch_source: str
    attempt_no: int
    filename: str
    relpath: str
    sha256: str
    size: int
    title: str
    written_at: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ReceiptView:
    """来源回执或失败回执。"""

    receipt_id: str
    receipt_type: str
    run_id: str | None
    task_id: str | None
    trigger: str | None
    batch_name: str | None
    batch_source: str | None
    logical_date: str | None
    attempt_no: int | None
    issue_no: str | None
    created_at: str
    original_params: dict[str, Any]
    artifact: dict[str, Any] | None
    publication_id: str | None
    stop_point: str | None
    reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class PublicationView:
    """一条实际发布记录（只有真正发布成功的运行才有）。"""

    publication_id: str
    run_id: str
    receipt_id: str
    issue_no: str
    logical_date: str
    batch_name: str
    batch_source: str
    attempt_no: int
    artifact_relpath: str
    sha256: str
    published_at: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class RejectionView:
    """一次被原规则拒收的显式提交（保留原始批名字面量）。"""

    rejection_id: str
    ts: str
    raw_batch_name: Any
    reason: str
    params: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class RunView:
    """一次任务运行的聚合视图：动作、成品、回执、发布关系一览。"""

    run_id: str
    task_name: str | None
    trigger: str | None
    batch_name: str | None
    batch_source: str | None
    logical_date: str | None
    issue_no: str | None
    attempt_no: int | None
    status: str
    stop_point: str | None
    stop_reason: str | None
    started_at: str | None
    updated_at: str | None
    action_seqs: list[int] = dataclasses.field(default_factory=list)
    artifact: ArtifactView | None = None
    receipt: ReceiptView | None = None
    failure_receipt: ReceiptView | None = None
    publication: PublicationView | None = None
    duplicate_delivery_count: int = 0
    duplicate_of: str | None = None
    directives: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        return data


@dataclasses.dataclass(frozen=True)
class ReportDocument:
    """可读取的日报成品（文件内容 + 交接元数据）。"""

    artifact: ArtifactView
    path: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'artifact': self.artifact.to_dict(),
            'path': self.path,
            'text': self.text,
        }
