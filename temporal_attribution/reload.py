"""确定性重载。

一份仓库快照由两类原始来件加上授权清单构成。重载时：
- 来件来源必须在授权清单内，未授权来源的件被拒绝并记入事件日志；
- 接受后的规范化状态只取决于件内容本身，与到达先后、是否重复到达无关，
  因此两次不同顺序的重放会得到相同的版本指纹和相同的归属视图。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Union

from temporal_attribution.ledger import Ledger, LoadResult
from temporal_attribution.model import (
    DocKind,
    GroupWarrant,
    RelationReport,
)

Document = Union[RelationReport, GroupWarrant]


@dataclass(frozen=True, slots=True)
class Warehouse:
    """待重载的原始件与授权清单的不可变快照。"""

    documents: tuple[Document, ...]
    authorized_sources: frozenset[str]


def reload_warehouse(warehouse: Warehouse) -> tuple[Ledger, LoadResult]:
    """按快照重建台账；授权核验失败与重复件都只产生拒绝事件。"""
    ledger = Ledger(authorized_sources=warehouse.authorized_sources)
    for doc in warehouse.documents:
        ledger.ingest(doc)
    return ledger, ledger.finalize()


def _ledger_lines(ledger: Ledger) -> tuple[str, ...]:
    lines: list[str] = []
    for relation_id in sorted(ledger.relation_ids()):
        for report in sorted(
            ledger.reports(relation_id), key=lambda item: item.doc_id
        ):
            lines.append(
                "|".join(
                    (
                        DocKind.RELATION_REPORT.value,
                        report.doc_id,
                        report.relation_id,
                        report.measured_at.isoformat(),
                        report.issued_at.isoformat(),
                        report.source,
                    )
                )
            )
        for warrant in sorted(
            ledger.warrants(relation_id), key=lambda item: item.doc_id
        ):
            valid_to = "" if warrant.valid_to is None else warrant.valid_to.isoformat()
            corrects = "" if warrant.corrects_doc_id is None else warrant.corrects_doc_id
            lines.append(
                "|".join(
                    (
                        DocKind.GROUP_WARRANT.value,
                        warrant.doc_id,
                        warrant.relation_id,
                        warrant.group_name,
                        warrant.valid_from.isoformat(),
                        valid_to,
                        warrant.issued_at.isoformat(),
                        warrant.source,
                        corrects,
                    )
                )
            )
    return tuple(lines)


def canonical_version(ledger: Ledger) -> str:
    """台账接受状态的规范化指纹，与到达顺序和重复到达无关。"""
    digest = hashlib.sha256()
    for line in _ledger_lines(ledger):
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()
