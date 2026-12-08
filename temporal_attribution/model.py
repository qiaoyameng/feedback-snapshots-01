"""领域模型：两类原始来件、批准授权、视图段与版本。

所有时间均使用 ``datetime``（建议带时区；测试中使用朴素时间）。半开区间
``[start, end)`` 统一用 Python 切片语义表达，``end`` 为 ``None`` 表示开放末端。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Mapping, Optional


class DocKind(str, Enum):
    """原始来件种类。"""

    RELATION_REPORT = "relation_report"  # 甲件：关系号 + 测量时刻
    GROUP_WARRANT = "group_warrant"  # 乙件：具名组 + 有效期 + 签发时刻


class SegmentStatus(str, Enum):
    """归属段状态。"""

    ATTRIBUTED = "attributed"  # 有且仅有一份有效乙件支持
    FROZEN_DISPUTE = "frozen_dispute"  # 两份同权证据在该业务时段互相抵触
    UNSUPPORTED = "unsupported"  # 业务上有测量，但没有任何批准文件支持


@dataclass(frozen=True, slots=True)
class RelationReport:
    """甲件：关系号与测量时刻。

    同一关系的多份甲件定义该关系在业务时间轴上被观测到的范围；它本身不含
    具名组，不能产生归属，只能界定需要授权覆盖的业务区间。
    """

    doc_id: str
    relation_id: str
    measured_at: datetime
    issued_at: datetime
    source: str = ""


@dataclass(frozen=True, slots=True)
class GroupWarrant:
    """乙件：具名组、有效期与签发时刻。

    ``corrects_doc_id`` 非空时为局部更正件：它只在自身有效期内替代被更正件，
    不涉及其余旧时段；被更正件在更正区间之外继续有效。
    """

    doc_id: str
    relation_id: str
    group_name: str
    valid_from: datetime
    valid_to: Optional[datetime]
    issued_at: datetime
    source: str = ""
    corrects_doc_id: Optional[str] = None

    @property
    def is_correction(self) -> bool:
        return self.corrects_doc_id is not None

    def covers(self, moment: datetime) -> bool:
        if moment < self.valid_from:
            return False
        return self.valid_to is None or moment < self.valid_to


@dataclass(frozen=True, slots=True)
class Authorization:
    """经核验后可参与归属的批准文件（由乙件派生）。

    更正件与被更正件在同一业务时刻不会同时生效：更正件把被更正件在其有效期
    内的授权裁掉，二者的业务区间因此互不重叠。
    """

    doc_id: str
    relation_id: str
    group_name: str
    valid_from: datetime
    valid_to: Optional[datetime]
    issued_at: datetime
    supersedes: Optional[str] = None

    def covers(self, moment: datetime) -> bool:
        if moment < self.valid_from:
            return False
        return self.valid_to is None or moment < self.valid_to


@dataclass(frozen=True, slots=True)
class Segment:
    """视图中的一个同质归属段（半开区间）。

    ``terminal`` 为真时该段是关系观测域的末段，``valid_to`` 含末端，
    因此最后一次测量时刻本身也可被查询到。
    """

    valid_from: datetime
    valid_to: Optional[datetime]
    status: SegmentStatus
    group_name: Optional[str]
    supporting_doc_ids: tuple[str, ...] = field(default_factory=tuple)
    measured: bool = True
    terminal: bool = False

    def covers(self, moment: datetime) -> bool:
        if moment < self.valid_from:
            return False
        if self.valid_to is None:
            return True
        if self.terminal and moment == self.valid_to:
            return True
        return moment < self.valid_to


@dataclass(frozen=True, slots=True)
class Version:
    """一次发布产生的不可变视图版本。"""

    version_id: int
    published_at: datetime
    # 本版本与上一版本相比真正重算过的关系号
    changed_relations: frozenset[str]
    # 每个关系的归属段；旧版本整体保留，可随时复核。发布器使用分层映射，
    # 未变化的关系在版本间共享同一份段元组引用
    relations: Mapping[str, tuple[Segment, ...]]

    def view(self, relation_id: str) -> tuple[Segment, ...]:
        return self.relations.get(relation_id, ())

    def group_at(
        self, relation_id: str, valid_at: datetime
    ) -> tuple[SegmentStatus, Optional[str], tuple[str, ...]]:
        """按业务时刻查询本版本当时给出的归属。"""
        for segment in self.relations.get(relation_id, ()):
            if segment.covers(valid_at):
                return segment.status, segment.group_name, segment.supporting_doc_ids
        raise KeyError(f"relation {relation_id!r} has no segment covering {valid_at!r}")


@dataclass(frozen=True, slots=True)
class LoadEvent:
    """重载事件流中的一条确定性记录。"""

    seq: int
    accepted: bool
    kind: DocKind
    doc_id: str
    reason: str = ""
