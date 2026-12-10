"""Data models and audit records for catalog dispatch.

Every observable fact in the story is represented by an explicit record so
that the two actual fetch locations, the source confirmed by each category
and every cancellation point can be cross-checked after the run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class FetchResponse:
    """The original material delivered by one underlying request."""

    url: str
    body: bytes = b""
    status: int = 200
    source: Optional[str] = None
    material: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def material_id(self):
        return self.material or self.source or self.url

    def to_dict(self):
        return {
            "url": self.url,
            "status": self.status,
            "source": self.source,
            "material": self.material_id,
            "body_bytes": len(self.body or b""),
            "body_preview": (self.body or b"")[:80].decode("utf-8", "replace"),
        }


@dataclass
class Category:
    """A catalog category (one consumer side of the dispatch story)."""

    id: str
    name: str = ""
    base_url: Optional[str] = None

    def __post_init__(self):
        if not self.id:
            raise ValueError("category id is required")
        if not self.name:
            self.name = self.id

    def key_for(self, link=None, url=None):
        from .links import address_key

        return address_key(base_url=self.base_url, link=link, url=url)


@dataclass
class FetchRecord:
    """One actual underlying fetch.

    Coalesced category waiters share a single fetch record; the record keeps
    the waiter sets at start and at completion so the shared-request
    delivery can be verified.
    """

    seq: int
    job_id: str
    shift_id: str
    key: str
    url: str
    started_at: float
    status: str = "in_flight"  # in_flight | delivered | failed | orphaned_late
    finished_at: Optional[float] = None
    material: Optional[str] = None
    status_code: Optional[int] = None
    error: Optional[str] = None
    waiters_at_start: List[str] = field(default_factory=list)
    waiters_at_completion: List[str] = field(default_factory=list)
    shared: bool = False

    def to_dict(self):
        return {
            "seq": self.seq,
            "job_id": self.job_id,
            "shift_id": self.shift_id,
            "key": self.key,
            "url": self.url,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status": self.status,
            "material": self.material,
            "status_code": self.status_code,
            "error": self.error,
            "waiters_at_start": list(self.waiters_at_start),
            "waiters_at_completion": list(self.waiters_at_completion),
            "shared": self.shared,
        }


@dataclass
class CancelRecord:
    """A category subscription cancellation with its exact timing."""

    seq: int
    category: str
    key: str
    url: str
    shift_id: str
    cancelled_at: float
    order: int
    remaining_waiters: int
    shared_request_continued: bool
    job_id: str
    reason: str = ""

    def to_dict(self):
        return dict(self.__dict__)


@dataclass
class Confirmation:
    """A category's confirmed source relationship.

    Relationships are kept across shift boundaries: a category that already
    received its material keeps confirming the same source in later shifts
    without issuing a new request.
    """

    category: str
    key: str
    url: str
    material: str
    confirmed_at: float
    shift_id: str
    seq: int
    reissued: bool = False
    response: Optional[FetchResponse] = field(default=None, repr=False, compare=False)

    def to_dict(self):
        return {
            "category": self.category,
            "key": self.key,
            "url": self.url,
            "material": self.material,
            "confirmed_at": self.confirmed_at,
            "shift_id": self.shift_id,
            "seq": self.seq,
            "reissued": self.reissued,
        }


@dataclass
class OrphanRecord:
    """A late body whose shared request had no waiting category.

    Such a body belongs to the shift that started the request and is never
    appended to a later (new) shift's records or confirmations.
    """

    seq: int
    job_id: str
    originating_shift: str
    key: str
    url: str
    arrived_at: float
    material: Optional[str]
    note: str = ""

    def to_dict(self):
        return dict(self.__dict__)


@dataclass
class ShiftRecord:
    """The ledger of one shift (round). Records never leak across shifts."""

    id: str
    label: str
    started_at: float
    fetch_records: List[FetchRecord] = field(default_factory=list)
    cancellations: List[CancelRecord] = field(default_factory=list)
    confirmations: List[Confirmation] = field(default_factory=list)
    late_bodies: List[OrphanRecord] = field(default_factory=list)
    closed_at: Optional[float] = None

    @property
    def request_count(self):
        return len(self.fetch_records)

    def to_dict(self):
        return {
            "id": self.id,
            "label": self.label,
            "started_at": self.started_at,
            "closed_at": self.closed_at,
            "request_count": self.request_count,
            "fetch_records": [record.to_dict() for record in self.fetch_records],
            "cancellations": [record.to_dict() for record in self.cancellations],
            "confirmations": [record.to_dict() for record in self.confirmations],
            "late_bodies": [record.to_dict() for record in self.late_bodies],
        }


@dataclass
class AuditReport:
    """The cross-checkable reconciliation of a dispatch run."""

    generated_at: float
    current_shift_id: str
    shifts: List[ShiftRecord]
    actual_fetches: List[FetchRecord]
    cancellations: List[CancelRecord]
    relationships: Dict[str, Confirmation]
    orphaned_late_bodies: List[OrphanRecord]
    transport_calls: List[Dict[str, Any]] = field(default_factory=list)

    def requests_per_shift(self):
        return {shift.id: shift.request_count for shift in self.shifts}

    def category_sources(self):
        return {category: confirmation.to_dict()
                for category, confirmation in self.relationships.items()}

    def to_dict(self):
        return {
            "generated_at": self.generated_at,
            "current_shift_id": self.current_shift_id,
            "requests_per_shift": self.requests_per_shift(),
            "actual_fetches": [record.to_dict() for record in self.actual_fetches],
            "cancellations": [record.to_dict() for record in self.cancellations],
            "category_sources": self.category_sources(),
            "relationships": [item.to_dict() for item in self.relationships.values()],
            "orphaned_late_bodies": [record.to_dict() for record in self.orphaned_late_bodies],
            "shifts": [shift.to_dict() for shift in self.shifts],
            "transport_calls": self.transport_calls,
        }

    def to_json(self, indent=2):
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent, default=str)

    def render_text(self):
        lines = []
        lines.append("库存目录共享详情取数核对报告")
        lines.append("=" * 64)
        lines.append("当前班次: %s" % self.current_shift_id)
        lines.append("各班次新请求量: %s" % self.requests_per_shift())
        lines.append("")
        lines.append("一、两处（及全部）实际取数")
        lines.append("-" * 64)
        if not self.actual_fetches:
            lines.append("  （无实际请求）")
        for record in self.actual_fetches:
            waiters = ",".join(record.waiters_at_start) or "-"
            survivors = ",".join(record.waiters_at_completion) or "-"
            lines.append(
                "  #%02d [%s] %s" % (record.seq, record.shift_id, record.url)
            )
            lines.append(
                "       状态=%s 物料=%s 开始等待者=[%s] 交付时等待者=[%s] 共享=%s"
                % (record.status, record.material or "-", waiters, survivors,
                   "是" if record.shared else "否")
            )
        lines.append("")
        lines.append("二、每个分类确认的来源（跨班次保持）")
        lines.append("-" * 64)
        if not self.relationships:
            lines.append("  （尚无分类确认来源）")
        for category, confirmation in self.relationships.items():
            lines.append(
                "  %-18s -> %s | 物料=%s | 确认于 %s @%s%s"
                % (category, confirmation.url, confirmation.material,
                   confirmation.confirmed_at, confirmation.shift_id,
                   "（本班补发）" if confirmation.reissued else "（沿用已确认关系）")
            )
        lines.append("")
        lines.append("三、取消时点")
        lines.append("-" * 64)
        if not self.cancellations:
            lines.append("  （无取消）")
        for record in self.cancellations:
            lines.append(
                "  #%02d 分类=%-14s @%s 班次=%s 剩余等待者=%d 共享请求继续=%s 原因=%s"
                % (record.order, record.category, record.cancelled_at,
                   record.shift_id, record.remaining_waiters,
                   "是" if record.shared_request_continued else "否",
                   record.reason or "-")
            )
        lines.append("")
        lines.append("四、两边均取消后的晚到正文（不进入新班次记录）")
        lines.append("-" * 64)
        if not self.orphaned_late_bodies:
            lines.append("  （无晚到正文）")
        for record in self.orphaned_late_bodies:
            lines.append(
                "  #%02d 原属班次=%s %s 物料=%s | %s"
                % (record.seq, record.originating_shift, record.url,
                   record.material or "-", record.note)
            )
        lines.append("")
        lines.append("五、班次台账")
        lines.append("-" * 64)
        for shift in self.shifts:
            lines.append(
                "  %s (%s): 实际请求=%d 取消=%d 确认=%d 晚到隔离=%d 已关闭=%s"
                % (shift.id, shift.label, shift.request_count,
                   len(shift.cancellations), len(shift.confirmations),
                   len(shift.late_bodies), shift.closed_at is not None)
            )
        if self.transport_calls:
            lines.append("")
            lines.append("六、传输层原始调用（与实际取数逐条对应）")
            lines.append("-" * 64)
            for call in self.transport_calls:
                lines.append("  seq=%s url=%s" % (call.get("seq"), call.get("url")))
        return "\n".join(lines)
