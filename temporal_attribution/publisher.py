"""增量发布器。

每次发布只重算台账中自上一版以来发生变化的关系，其余关系段以原对象引用
直接继承，因此百万级历史中极短范围的改签只付出局部代价；所有历史版本
整体保留，两个版本可同时被查询与复核。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Optional

from temporal_attribution.engine import materialize_relation
from temporal_attribution.ledger import Ledger
from temporal_attribution.model import Segment, Version


class LayeredRelations(Mapping):
    """版本间共享的分层只读映射。

    新版本只写入一个薄薄的覆盖层，未变化关系的键与段元组都沿父层解析，
    因而发布不需要复制整卷字典，额外内存只随真正改签的关系数增长。
    """

    __slots__ = ("_parent", "_overlay")

    def __init__(
        self,
        parent: Optional["LayeredRelations"],
        overlay: dict[str, tuple[Segment, ...]],
    ) -> None:
        self._parent = parent
        self._overlay = overlay

    def __getitem__(self, key: str) -> tuple[Segment, ...]:
        if key in self._overlay:
            return self._overlay[key]
        if self._parent is not None:
            return self._parent[key]
        raise KeyError(key)

    def __iter__(self):
        if self._parent is None:
            yield from self._overlay
            return
        seen = set(self._overlay)
        yield from self._overlay
        for key in self._parent:
            if key not in seen:
                seen.add(key)
                yield key

    def __len__(self) -> int:
        if self._parent is None:
            return len(self._overlay)
        return len(set(self._parent) | set(self._overlay))


class Publisher:
    """在同一份追加式台账上产出不可变的归属视图版本。"""

    def __init__(self, ledger: Ledger) -> None:
        self._ledger = ledger
        self._versions: dict[int, Version] = {}
        self._latest_id: Optional[int] = None

    @property
    def ledger(self) -> Ledger:
        return self._ledger

    @property
    def latest(self) -> Optional[Version]:
        if self._latest_id is None:
            return None
        return self._versions[self._latest_id]

    def version(self, version_id: int) -> Version:
        return self._versions[version_id]

    def versions(self) -> tuple[Version, ...]:
        return tuple(self._versions[vid] for vid in sorted(self._versions))

    def publish(self, published_at: datetime) -> Version:
        previous = self.latest
        dirty = self._ledger.dirty_relations()

        if previous is None:
            relation_ids = self._ledger.relation_ids()
            parent: Optional[LayeredRelations] = None
        else:
            relation_ids = dirty
            parent = previous.relations  # type: ignore[assignment]

        overlay: dict[str, tuple[Segment, ...]] = {}
        for relation_id in sorted(relation_ids):
            overlay[relation_id] = materialize_relation(
                self._ledger.reports(relation_id),
                self._ledger.warrants(relation_id),
            )

        version = Version(
            version_id=(previous.version_id + 1) if previous else 1,
            published_at=published_at,
            changed_relations=frozenset(dirty),
            relations=LayeredRelations(parent, overlay),
        )
        self._ledger.mark_published(dirty)
        self._versions[version.version_id] = version
        self._latest_id = version.version_id
        return version

    def view_as_of(
        self, relation_id: str, as_of: datetime
    ) -> tuple[Segment, ...]:
        """不发布新版本，直接按“当时所知资料”复现归属视图。"""
        return materialize_relation(
            self._ledger.reports(relation_id),
            self._ledger.warrants(relation_id),
            as_of=as_of,
        )


def same_views(left: Version, right: Version) -> bool:
    """比较两个版本的归属内容是否逐段一致（忽略版本号与发布时刻）。"""
    return dict(left.relations) == dict(right.relations)
