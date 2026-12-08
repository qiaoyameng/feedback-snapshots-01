"""列存追加式台账。

原始来件一旦接受即不可变地追加到按类型分列的数组中；重复件按 ``doc_id``
幂等去重，更正件必须指向同关系下已存在的乙件，否则作为悬空引用拒绝。
所有接受/拒绝都落入确定性事件日志，重载时可逐条比对。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union

from temporal_attribution.model import (
    DocKind,
    GroupWarrant,
    LoadEvent,
    RelationReport,
)

Document = Union[RelationReport, GroupWarrant]


@dataclass(frozen=True, slots=True)
class LoadResult:
    """一次（批）载入的确定性结果。"""

    events: tuple[LoadEvent, ...]
    accepted_ids: frozenset[str]
    rejected: tuple[LoadEvent, ...]

    @property
    def accepted_count(self) -> int:
        return len(self.accepted_ids)

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)


class Ledger:
    """只追加的原始件台账（列式存储）。"""

    def __init__(self, authorized_sources: Optional[frozenset[str]] = None) -> None:
        self._authorized_sources = authorized_sources
        self._report_doc_ids: list[str] = []
        self._report_relation_ids: list[str] = []
        self._report_measured: list = []
        self._report_issued: list = []
        self._report_sources: list[str] = []

        self._warrant_doc_ids: list[str] = []
        self._warrant_relation_ids: list[str] = []
        self._warrant_groups: list[str] = []
        self._warrant_valid_from: list = []
        self._warrant_valid_to: list[Optional[object]] = []
        self._warrant_issued: list = []
        self._warrant_sources: list[str] = []
        self._warrant_corrects: list[Optional[str]] = []

        self._doc_index: dict[str, tuple[DocKind, int]] = {}
        self._report_positions: dict[str, list[int]] = {}
        self._warrant_positions: dict[str, list[int]] = {}
        self._pending_corrections: list[GroupWarrant] = []
        self._pending_ids: set[str] = set()
        self._events: list[LoadEvent] = []
        self._seq = 0
        self._dirty: set[str] = set()

    # ------------------------------------------------------------------ 载入

    def ingest(self, doc: Document) -> bool:
        """接受一份来件；重复或非法件拒绝并记录事件，绝不抛出异常。

        更正件先于被更正件到达时进入挂起队列且不产生事件，待目标件到达后
        自动受理；始终无法解析的更正由 :meth:`finalize` 统一记为悬空拒绝。
        """
        kind = (
            DocKind.RELATION_REPORT
            if isinstance(doc, RelationReport)
            else DocKind.GROUP_WARRANT
        )
        existing = self._doc_index.get(doc.doc_id)
        if existing is not None or doc.doc_id in self._pending_ids:
            if existing is not None and not self._same_payload(doc, existing):
                self._record(False, kind, doc.doc_id, "duplicate_conflict")
                return False
            self._record(False, kind, doc.doc_id, "duplicate_ignored")
            return False

        if isinstance(doc, GroupWarrant):
            if (
                self._authorized_sources is not None
                and doc.source not in self._authorized_sources
            ):
                self._record(False, kind, doc.doc_id, "unauthorized_source")
                return False
            if doc.valid_to is not None and doc.valid_to <= doc.valid_from:
                self._record(False, kind, doc.doc_id, "invalid_validity_window")
                return False
            if doc.is_correction:
                target = self._doc_index.get(doc.corrects_doc_id)
                if target is None or target[0] is not DocKind.GROUP_WARRANT:
                    self._pending_corrections.append(doc)
                    self._pending_ids.add(doc.doc_id)
                    return False
                target_relation = self._warrant_relation_ids[target[1]]
                if target_relation != doc.relation_id:
                    self._record(False, kind, doc.doc_id, "correction_cross_relation")
                    return False
            column_position = len(self._warrant_doc_ids)
            self._append_warrant(doc)
        else:
            column_position = len(self._report_doc_ids)
            self._append_report(doc)

        self._doc_index[doc.doc_id] = (kind, column_position)
        self._dirty.add(doc.relation_id)
        self._record(True, kind, doc.doc_id)
        self._drain_pending_corrections()
        return True

    def _drain_pending_corrections(self) -> None:
        progressed = True
        while progressed:
            progressed = False
            pending = self._pending_corrections
            self._pending_corrections = []
            for correction in pending:
                self._pending_ids.discard(correction.doc_id)
                if self.ingest(correction):
                    progressed = True
                # 仍未解析的更正会在 ingest 内重新进入挂起队列

    def finalize(self) -> LoadResult:
        """结束一批重载：把始终无法解析的更正按 doc_id 确定性记为悬空拒绝。

        可重复调用；终结之后若又有新的挂起更正，下一次调用仍会处理它们。
        """
        for correction in sorted(
            self._pending_corrections, key=lambda item: item.doc_id
        ):
            self._pending_ids.discard(correction.doc_id)
            self._record(
                False,
                DocKind.GROUP_WARRANT,
                correction.doc_id,
                "dangling_correction",
            )
        self._pending_corrections = []
        return self.result_snapshot()

    def ingest_many(self, docs: tuple[Document, ...]) -> LoadResult:
        before = len(self._events)
        accepted_before = set(self._doc_index)
        for doc in docs:
            self.ingest(doc)
        events = tuple(self._events[before:])
        accepted_now = set(self._doc_index) - accepted_before
        return LoadResult(
            events=events,
            accepted_ids=frozenset(accepted_now),
            rejected=tuple(event for event in events if not event.accepted),
        )

    # -------------------------------------------------------------- 查询接口

    @property
    def events(self) -> tuple[LoadEvent, ...]:
        return tuple(self._events)

    def result_snapshot(self) -> LoadResult:
        return LoadResult(
            events=tuple(self._events),
            accepted_ids=frozenset(self._doc_index),
            rejected=tuple(event for event in self._events if not event.accepted),
        )

    def relation_ids(self) -> frozenset[str]:
        ids = set(self._report_positions)
        ids.update(self._warrant_positions)
        return frozenset(ids)

    def reports(self, relation_id: str) -> tuple[RelationReport, ...]:
        return tuple(
            RelationReport(
                doc_id=self._report_doc_ids[i],
                relation_id=relation_id,
                measured_at=self._report_measured[i],
                issued_at=self._report_issued[i],
                source=self._report_sources[i],
            )
            for i in self._report_positions.get(relation_id, ())
        )

    def warrants(self, relation_id: str) -> tuple[GroupWarrant, ...]:
        return tuple(
            GroupWarrant(
                doc_id=self._warrant_doc_ids[i],
                relation_id=relation_id,
                group_name=self._warrant_groups[i],
                valid_from=self._warrant_valid_from[i],
                valid_to=self._warrant_valid_to[i],
                issued_at=self._warrant_issued[i],
                source=self._warrant_sources[i],
                corrects_doc_id=self._warrant_corrects[i],
            )
            for i in self._warrant_positions.get(relation_id, ())
        )

    def has_document(self, doc_id: str) -> bool:
        return doc_id in self._doc_index

    def dirty_relations(self) -> frozenset[str]:
        return frozenset(self._dirty)

    def mark_published(self, relation_ids: frozenset[str]) -> None:
        self._dirty.difference_update(relation_ids)

    # -------------------------------------------------------------- 内部辅助

    def _append_report(self, doc: RelationReport) -> None:
        position = len(self._report_doc_ids)
        self._report_doc_ids.append(doc.doc_id)
        self._report_relation_ids.append(doc.relation_id)
        self._report_measured.append(doc.measured_at)
        self._report_issued.append(doc.issued_at)
        self._report_sources.append(doc.source)
        self._report_positions.setdefault(doc.relation_id, []).append(position)

    def _append_warrant(self, doc: GroupWarrant) -> None:
        position = len(self._warrant_doc_ids)
        self._warrant_doc_ids.append(doc.doc_id)
        self._warrant_relation_ids.append(doc.relation_id)
        self._warrant_groups.append(doc.group_name)
        self._warrant_valid_from.append(doc.valid_from)
        self._warrant_valid_to.append(doc.valid_to)
        self._warrant_issued.append(doc.issued_at)
        self._warrant_sources.append(doc.source)
        self._warrant_corrects.append(doc.corrects_doc_id)
        self._warrant_positions.setdefault(doc.relation_id, []).append(position)

    def _same_payload(self, doc: Document, existing: tuple[DocKind, int]) -> bool:
        kind, position = existing
        if isinstance(doc, RelationReport):
            return (
                kind is DocKind.RELATION_REPORT
                and doc.relation_id == self._report_relation_ids[position]
                and doc.measured_at == self._report_measured[position]
                and doc.issued_at == self._report_issued[position]
                and doc.source == self._report_sources[position]
            )
        return (
            kind is DocKind.GROUP_WARRANT
            and doc.relation_id == self._warrant_relation_ids[position]
            and doc.group_name == self._warrant_groups[position]
            and doc.valid_from == self._warrant_valid_from[position]
            and doc.valid_to == self._warrant_valid_to[position]
            and doc.issued_at == self._warrant_issued[position]
            and doc.source == self._warrant_sources[position]
            and doc.corrects_doc_id == self._warrant_corrects[position]
        )

    def _record(
        self, accepted: bool, kind: DocKind, doc_id: str, reason: str = ""
    ) -> None:
        self._seq += 1
        self._events.append(
            LoadEvent(
                seq=self._seq,
                accepted=accepted,
                kind=kind,
                doc_id=doc_id,
                reason=reason,
            )
        )
