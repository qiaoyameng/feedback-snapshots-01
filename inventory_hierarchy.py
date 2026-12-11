"""Temporal inventory hierarchy with deduplicated goods and path provenance.

The module is intentionally framework independent.  It models group-to-group
DAG edges and item-to-group memberships as effective intervals, so reports can
be reconstructed at a business date or frozen as immutable daily snapshots.
"""

from __future__ import annotations

import argparse
import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import count
from typing import Any, Literal

__all__ = [
    "Change",
    "ChangeTransaction",
    "CycleDetectedError",
    "DataDict",
    "InventoryHierarchy",
    "InventoryLedger",
    "InventoryReportEngine",
    "InventorySystem",
    "UnknownEntityError",
    "build_narrative_demo",
    "find_cycle",
    "run_narrative_self_check",
    "time_key",
]


class DataDict(dict):
    """Dictionary that also exposes top-level report fields as attributes."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


class InventoryHierarchyError(RuntimeError):
    """Base class for inventory hierarchy failures."""


class UnknownEntityError(InventoryHierarchyError):
    """A referenced group, item, or relation does not exist."""


class CycleDetectedError(InventoryHierarchyError):
    """A proposed set of parent edges contains a directed cycle."""

    def __init__(
        self,
        message: str,
        cycle: Sequence[str] | None = None,
        changes: Sequence[Change] | None = None,
    ) -> None:
        super().__init__(message)
        self.cycle = list(cycle or [])
        self.changes = list(changes or [])


@dataclass
class GroupRecord:
    id: str
    name: str
    warehouse_id: str | None = None
    effective_at: Any = 0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ItemRecord:
    id: str
    name: str | None = None
    warehouse_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParentEdge:
    id: str
    child_id: str
    parent_id: str
    scope_id: str | None
    valid_from: Any
    valid_to: Any | None
    order_id: str | None = None


@dataclass
class GroupMembership:
    id: str
    item_id: str
    group_id: str
    scope_id: str | None
    valid_from: Any
    valid_to: Any | None
    order_id: str | None = None


@dataclass
class Change:
    """One proposed graph or inventory mutation.

    A batch may contain several changes.  Cycle validation is performed over
    the complete candidate graph before any committed state is changed.
    """

    kind: str
    change_id: str | None = None
    order_id: str | None = None
    scope_id: str | None = None
    effective_at: Any = 0
    child_id: str | None = None
    parent_id: str | None = None
    old_parent_id: str | None = None
    new_parent_id: str | None = None
    item_id: str | None = None
    group_id: str | None = None
    name: str | None = None
    warehouse_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class QueryStats:
    groups_visited: int = 0
    membership_sets_visited: int = 0
    membership_records_scanned: int = 0
    unique_items_seen: int = 0

    def add(self, other: QueryStats) -> None:
        self.groups_visited += other.groups_visited
        self.membership_sets_visited += other.membership_sets_visited
        self.membership_records_scanned += other.membership_records_scanned
        self.unique_items_seen += other.unique_items_seen

    def to_dict(self) -> dict[str, int]:
        return {
            "groups_visited": self.groups_visited,
            "membership_sets_visited": self.membership_sets_visited,
            "membership_records_scanned": self.membership_records_scanned,
            "unique_items_seen": self.unique_items_seen,
        }


@dataclass
class GraphView:
    parents: dict[str, set[str]]
    children: dict[str, set[str]]
    memberships: dict[str, set[str]]
    group_names: dict[str, str]
    item_names: dict[str, str]
    item_order: tuple[str, ...] = ()


@dataclass(frozen=True)
class PublishedDailyReport:
    id: str
    report_date: Any
    version: int
    group_reports: dict[str, DataDict]

    def to_dict(self) -> DataDict:
        return DataDict(
            report_id=self.id,
            id=self.id,
            report_date=self.report_date,
            version=self.version,
            group_reports=copy.deepcopy(self.group_reports),
        )


def time_key(value: Any) -> Any:
    """Normalize common date/version values to comparable scalar keys."""
    if value is None:
        return 0
    if isinstance(value, datetime):
        return int(value.timestamp())
    if isinstance(value, date):
        return value.toordinal()
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)

    text = str(value).strip()
    try:
        return date.fromisoformat(text).toordinal()
    except ValueError:
        pass
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except ValueError:
        pass
    try:
        return int(text)
    except ValueError:
        return text


def interval_contains(valid_from: Any, valid_to: Any | None, as_of: Any) -> bool:
    point = time_key(as_of)
    if time_key(valid_from) > point:
        return False
    if valid_to is None:
        return True
    return point < time_key(valid_to)


def coerce_change(change: Change | Mapping[str, Any]) -> Change:
    if isinstance(change, Change):
        return change
    if not isinstance(change, dict):
        raise TypeError("Changes must be Change instances or dictionaries")
    payload = dict(change)
    kind = payload.pop("kind")
    return Change(kind=kind, **payload)


def find_cycle(parents: dict[str, set[str]]) -> list[str] | None:
    """Return one directed cycle in a child-to-parent adjacency graph."""
    white, gray, black = 0, 1, 2
    colors: dict[str, int] = {node: white for node in parents}

    for start in sorted(parents):
        if colors.get(start, white) != white:
            continue
        colors[start] = gray
        path = [start]
        stack: list[tuple[str, int]] = [(start, 0)]

        while stack:
            node, next_index = stack[-1]
            neighbors = sorted(parents.get(node, ()))
            if next_index < len(neighbors):
                neighbor = neighbors[next_index]
                stack[-1] = (node, next_index + 1)
                neighbor_color = colors.get(neighbor, white)
                if neighbor_color == gray:
                    cycle_start = path.index(neighbor)
                    return path[cycle_start:] + [neighbor]
                if neighbor_color == white:
                    colors[neighbor] = gray
                    path.append(neighbor)
                    stack.append((neighbor, 0))
            else:
                colors[node] = black
                stack.pop()
                if path and path[-1] == node:
                    path.pop()
    return None


def ancestor_closure(view: GraphView, group_id: str) -> set[str]:
    seen: set[str] = set()
    stack = [group_id]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(view.parents.get(current, ()))
    return seen


def descendant_closure(view: GraphView, group_id: str) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    stack = [group_id]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        ordered.append(current)
        children = sorted(view.children.get(current, ()))
        stack.extend(reversed(children))
    return ordered


def enumerate_paths(view: GraphView, start: str, target: str) -> list[list[str]]:
    results: list[list[str]] = []
    stack: list[tuple[str, list[str], frozenset[str]]] = [(start, [start], frozenset({start}))]
    while stack:
        current, path, seen = stack.pop()
        if current == target:
            results.append(path)
            continue
        neighbors = sorted(view.parents.get(current, ()))
        for neighbor in reversed(neighbors):
            if neighbor not in seen:
                stack.append(
                    (
                        neighbor,
                        path + [neighbor],
                        seen | frozenset({neighbor}),
                    )
                )
    return sorted(results, key=lambda route: tuple(route))


def collect_group_report(
    view: GraphView,
    group_id: str,
    stats: QueryStats | None = None,
) -> DataDict:
    query_stats = stats or QueryStats()
    group_order = descendant_closure(view, group_id)
    query_stats.groups_visited = len(group_order)

    item_union: set[str] = set()
    membership_occurrences = 0
    member_groups: dict[str, list[str]] = {}

    for current_group in group_order:
        members = view.memberships.get(current_group)
        if not members:
            continue
        query_stats.membership_sets_visited += 1
        query_stats.membership_records_scanned += len(members)
        membership_occurrences += len(members)
        for item_id in members:
            item_union.add(item_id)
            member_groups.setdefault(item_id, []).append(current_group)

    ordered_items = [item_id for item_id in view.item_order if item_id in item_union]
    ordered_items.extend(sorted(item_union.difference(ordered_items)))
    query_stats.unique_items_seen = len(ordered_items)

    paths_by_item: dict[str, list[list[str]]] = {}
    goods: list[DataDict] = []
    path_count = 0
    for item_id in ordered_items:
        routes: list[list[str]] = []
        for direct_group in member_groups.get(item_id, []):
            routes.extend(enumerate_paths(view, direct_group, group_id))
        routes = sorted(routes, key=lambda route: tuple(route))
        paths_by_item[item_id] = routes
        path_count += len(routes)
        goods.append(
            DataDict(
                id=item_id,
                item_id=item_id,
                name=view.item_names.get(item_id, item_id),
                paths=routes,
                path_count=len(routes),
            )
        )

    return DataDict(
        group_id=group_id,
        id=group_id,
        group_name=view.group_names.get(group_id, group_id),
        name=view.group_names.get(group_id, group_id),
        count=len(ordered_items),
        item_count=len(ordered_items),
        unique_count=len(ordered_items),
        total=len(ordered_items),
        item_ids=ordered_items,
        items=list(ordered_items),
        goods=goods,
        paths=paths_by_item,
        path_count=path_count,
        membership_occurrences=membership_occurrences,
        query_stats=query_stats.to_dict(),
    )


class ChangeTransaction:
    """A draft change set that is invisible to official reports until commit."""

    def __init__(self, system: InventoryHierarchy, transaction_id: str) -> None:
        self.system = system
        self.id = transaction_id
        self.changes: list[Change] = []
        self.status = "draft"
        self.receipt: DataDict | None = None

    def add(self, change: Change | dict[str, Any]) -> ChangeTransaction:
        if self.status != "draft":
            raise InventoryHierarchyError(f"Transaction {self.id} is {self.status}")
        self.changes.append(coerce_change(change))
        return self

    def preview_view(self) -> GraphView:
        parents = {
            child: set(parent_ids)
            for child, parent_ids in self.system._candidate_parents(self.changes).items()
        }
        children: dict[str, set[str]] = {}
        for child, parent_ids in parents.items():
            for parent in parent_ids:
                children.setdefault(parent, set()).add(child)

        memberships = {
            group_id: set(item_ids) for group_id, item_ids in self.system.member_index.items()
        }
        item_names = {item_id: item.name or item_id for item_id, item in self.system.items.items()}
        item_order = tuple(self.system.items.keys())
        group_names = {group_id: group.name for group_id, group in self.system.groups.items()}

        for change in self.changes:
            if change.kind == "add_group" and change.group_id:
                group_names[change.group_id] = change.name or change.group_id
            if change.kind == "add_item" and change.item_id:
                item_names[change.item_id] = change.name or change.item_id
                if change.item_id not in item_order:
                    item_order += (change.item_id,)
            if change.kind == "add_membership" and change.item_id and change.group_id:
                memberships.setdefault(change.group_id, set()).add(change.item_id)
            if change.kind in {"remove_membership", "retract_membership"}:
                if change.group_id and change.item_id:
                    memberships.get(change.group_id, set()).discard(change.item_id)

        return GraphView(
            parents=parents,
            children=children,
            memberships=memberships,
            group_names=group_names,
            item_names=item_names,
            item_order=item_order,
        )

    def preview_report(self, group_id: str) -> DataDict:
        return collect_group_report(self.preview_view(), group_id)

    def commit(self) -> DataDict:
        if self.status != "draft":
            raise InventoryHierarchyError(f"Transaction {self.id} is {self.status}")
        try:
            self.receipt = self.system.apply_changes(self.changes, round_id=self.id, atomic=True)
        except Exception:
            self.status = "failed"
            raise
        self.status = "committed"
        return self.receipt

    def abort(self) -> bool:
        if self.status == "committed":
            raise InventoryHierarchyError("A committed transaction cannot be aborted")
        self.status = "aborted"
        self.changes.clear()
        return True

    def __enter__(self) -> ChangeTransaction:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> Literal[False]:
        if self.status == "draft":
            self.abort()
        return False


class InventoryHierarchy:
    """Temporal DAG inventory service with distinct-good aggregation."""

    def __init__(self) -> None:
        self.groups: dict[str, GroupRecord] = {}
        self.items: dict[str, ItemRecord] = {}
        self.edges: list[ParentEdge] = []
        self.memberships: list[GroupMembership] = []
        self.parent_index: dict[str, set[str]] = {}
        self.child_index: dict[str, set[str]] = {}
        self.member_index: dict[str, set[str]] = {}
        self.daily_reports: dict[str, PublishedDailyReport] = {}
        self.daily_by_date: dict[Any, str] = {}
        self.receipts: list[DataDict] = []
        self.rounds: list[DataDict] = []
        self.revisions: dict[str, int] = {}
        self.version = 0
        self._counter = count(1)

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._counter):08d}"

    def _require_group(self, group_id: str) -> GroupRecord:
        try:
            return self.groups[group_id]
        except KeyError as exc:
            raise UnknownEntityError(f"Unknown group: {group_id}") from exc

    def _require_item(self, item_id: str) -> ItemRecord:
        try:
            return self.items[item_id]
        except KeyError as exc:
            raise UnknownEntityError(f"Unknown item: {item_id}") from exc

    def add_group(
        self,
        group_id: str,
        name: str | None = None,
        warehouse_id: str | None = None,
        effective_at: Any = 0,
        metadata: dict[str, Any] | None = None,
    ) -> GroupRecord:
        existing = self.groups.get(group_id)
        if existing is not None:
            if name is not None:
                existing.name = name
            if warehouse_id is not None:
                existing.warehouse_id = warehouse_id
            existing.metadata.update(metadata or {})
            return existing
        record = GroupRecord(
            id=group_id,
            name=name or group_id,
            warehouse_id=warehouse_id,
            effective_at=effective_at,
            metadata=metadata or {},
        )
        self.groups[group_id] = record
        self.parent_index.setdefault(group_id, set())
        self.child_index.setdefault(group_id, set())
        self.member_index.setdefault(group_id, set())
        return record

    def add_item(
        self,
        item_id: str,
        name: str | None = None,
        warehouse_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ItemRecord:
        existing = self.items.get(item_id)
        if existing is not None:
            if name is not None:
                existing.name = name
            if warehouse_id is not None:
                existing.warehouse_id = warehouse_id
            existing.metadata.update(metadata or {})
            return existing
        record = ItemRecord(
            id=item_id,
            name=name or item_id,
            warehouse_id=warehouse_id,
            metadata=metadata or {},
        )
        self.items[item_id] = record
        return record

    def add_parent(
        self,
        child_id: str,
        parent_id: str,
        *,
        scope_id: str | None = None,
        effective_at: Any = 0,
        order_id: str | None = None,
    ) -> DataDict:
        return self.apply_changes(
            [
                Change(
                    kind="add_parent",
                    child_id=child_id,
                    parent_id=parent_id,
                    scope_id=scope_id,
                    effective_at=effective_at,
                    order_id=order_id,
                )
            ]
        )

    def attach_item(
        self,
        item_id: str,
        group_id: str,
        *,
        name: str | None = None,
        warehouse_id: str | None = None,
        scope_id: str | None = None,
        effective_at: Any = 0,
        order_id: str | None = None,
    ) -> DataDict:
        if item_id not in self.items:
            self.add_item(item_id, name=name, warehouse_id=warehouse_id)
        return self.apply_changes(
            [
                Change(
                    kind="add_membership",
                    item_id=item_id,
                    group_id=group_id,
                    scope_id=scope_id,
                    effective_at=effective_at,
                    order_id=order_id,
                    name=name,
                    warehouse_id=warehouse_id,
                )
            ]
        )

    def move_subgroup(
        self,
        child_id: str,
        new_parent_id: str,
        *,
        old_parent_id: str | None = None,
        scope_id: str | None = None,
        effective_at: Any = 0,
        order_id: str | None = None,
    ) -> DataDict:
        return self.apply_changes(
            [
                Change(
                    kind="move_group",
                    child_id=child_id,
                    old_parent_id=old_parent_id,
                    new_parent_id=new_parent_id,
                    scope_id=scope_id,
                    effective_at=effective_at,
                    order_id=order_id,
                )
            ]
        )

    def remove_parent(
        self,
        child_id: str,
        parent_id: str,
        *,
        scope_id: str | None = None,
        effective_at: Any = 0,
        order_id: str | None = None,
    ) -> DataDict:
        return self.apply_changes(
            [
                Change(
                    kind="remove_parent",
                    child_id=child_id,
                    parent_id=parent_id,
                    scope_id=scope_id,
                    effective_at=effective_at,
                    order_id=order_id,
                )
            ]
        )

    def begin_transaction(self, transaction_id: str | None = None) -> ChangeTransaction:
        return ChangeTransaction(self, transaction_id or self._new_id("transaction"))

    def current_view(self) -> GraphView:
        parents = {
            group_id: set(parent_ids)
            for group_id, parent_ids in self.parent_index.items()
            if parent_ids
        }
        children: dict[str, set[str]] = {}
        for child_id, parent_ids in parents.items():
            for parent_id in parent_ids:
                children.setdefault(parent_id, set()).add(child_id)
        memberships = {
            group_id: set(item_ids) for group_id, item_ids in self.member_index.items() if item_ids
        }
        return GraphView(
            parents=parents,
            children=children,
            memberships=memberships,
            group_names={gid: group.name for gid, group in self.groups.items()},
            item_names={iid: item.name or iid for iid, item in self.items.items()},
            item_order=tuple(self.items.keys()),
        )

    def view_at(self, as_of: Any) -> GraphView:
        parents: dict[str, set[str]] = {}
        children: dict[str, set[str]] = {}
        memberships: dict[str, set[str]] = {}

        for edge in self.edges:
            if not interval_contains(edge.valid_from, edge.valid_to, as_of):
                continue
            parents.setdefault(edge.child_id, set()).add(edge.parent_id)
            children.setdefault(edge.parent_id, set()).add(edge.child_id)

        for membership in self.memberships:
            if not interval_contains(membership.valid_from, membership.valid_to, as_of):
                continue
            memberships.setdefault(membership.group_id, set()).add(membership.item_id)

        return GraphView(
            parents=parents,
            children=children,
            memberships=memberships,
            group_names={gid: group.name for gid, group in self.groups.items()},
            item_names={iid: item.name or iid for iid, item in self.items.items()},
            item_order=tuple(self.items.keys()),
        )

    def report_group(self, group_id: str, as_of: Any | None = None) -> DataDict:
        view = self.current_view() if as_of is None else self.view_at(as_of)
        return collect_group_report(view, group_id)

    def get_group_report(self, group_id: str, as_of: Any | None = None) -> DataDict:
        return self.report_group(group_id, as_of)

    def group_report(self, group_id: str, as_of: Any | None = None) -> DataDict:
        return self.report_group(group_id, as_of)

    def report_hierarchy(self, root_id: str, as_of: Any | None = None) -> DataDict:
        view = self.current_view() if as_of is None else self.view_at(as_of)
        group_order = descendant_closure(view, root_id)
        group_reports = {group_id: collect_group_report(view, group_id) for group_id in group_order}
        root_report = group_reports[root_id]
        return DataDict(
            root_id=root_id,
            root_name=view.group_names.get(root_id, root_id),
            as_of=as_of,
            count=root_report["count"],
            item_ids=root_report["item_ids"],
            groups=group_reports,
            group_reports=[group_reports[gid] for gid in group_order],
            layers=list(group_order),
        )

    def trace_item(self, item_id: str, group_id: str, as_of: Any | None = None) -> list[list[str]]:
        report = self.report_group(group_id, as_of=as_of)
        return report["paths"].get(item_id, [])

    def publish_daily_report(
        self,
        report_date: Any,
        group_ids: Sequence[str] | None = None,
        report_id: str | None = None,
    ) -> DataDict:
        targets = list(self.groups.keys()) if group_ids is None else list(group_ids)
        view = self.view_at(report_date)
        group_reports = {group_id: collect_group_report(view, group_id) for group_id in targets}
        snapshot = PublishedDailyReport(
            id=report_id or self._new_id("daily"),
            report_date=report_date,
            version=self.version,
            group_reports=group_reports,
        )
        self.daily_reports[snapshot.id] = snapshot
        self.daily_by_date[report_date] = snapshot.id
        return snapshot.to_dict()

    def get_daily_report(
        self,
        report_id: str | None = None,
        report_date: Any | None = None,
    ) -> DataDict:
        if report_id is not None:
            snapshot = self.daily_reports[report_id]
        elif report_date is not None:
            snapshot = self.daily_reports[self.daily_by_date[report_date]]
        else:
            raise ValueError("Provide report_id or report_date")
        return snapshot.to_dict()

    def daily_report(
        self,
        report_id: str | None = None,
        report_date: Any | None = None,
    ) -> DataDict:
        return self.get_daily_report(report_id=report_id, report_date=report_date)

    def _change_scope(self, change: Change) -> str | None:
        if change.scope_id:
            return change.scope_id
        if change.child_id and change.child_id in self.groups:
            return self.groups[change.child_id].warehouse_id
        if change.group_id and change.group_id in self.groups:
            return self.groups[change.group_id].warehouse_id
        if change.item_id and change.item_id in self.items:
            return self.items[change.item_id].warehouse_id
        return change.warehouse_id

    def _candidate_parents(self, changes: Sequence[Change]) -> dict[str, set[str]]:
        candidate = {
            group_id: set(parent_ids) for group_id, parent_ids in self.parent_index.items()
        }
        for change in changes:
            if change.kind == "add_parent":
                child = change.child_id
                parent = change.parent_id
                if child and parent:
                    candidate.setdefault(child, set()).add(parent)
                    candidate.setdefault(parent, set())
            elif change.kind == "remove_parent":
                child = change.child_id
                parent = change.parent_id
                if child and parent:
                    candidate.setdefault(child, set()).discard(parent)
            elif change.kind == "move_group":
                child = change.child_id
                old_parent = change.old_parent_id or change.parent_id
                new_parent = change.new_parent_id or change.parent_id
                if child:
                    candidate.setdefault(child, set())
                    if old_parent:
                        candidate[child].discard(old_parent)
                        candidate.setdefault(old_parent, set())
                    if new_parent:
                        candidate[child].add(new_parent)
                        candidate.setdefault(new_parent, set())
        return candidate

    def _validate_candidate(self, changes: Sequence[Change]) -> list[str] | None:
        cycle = find_cycle(self._candidate_parents(changes))
        if cycle is not None:
            raise CycleDetectedError(
                "The combined changes would create a group hierarchy cycle",
                cycle=cycle,
                changes=list(changes),
            )
        return cycle

    def _validate_change_references(self, changes: Sequence[Change]) -> None:
        planned_groups = set(self.groups)
        planned_items = set(self.items)
        for change in changes:
            if change.kind == "add_group" and change.group_id:
                planned_groups.add(change.group_id)
            if change.kind in {"add_item", "add_membership"} and change.item_id:
                planned_items.add(change.item_id)

        for change in changes:
            if change.kind in {"add_parent", "remove_parent"}:
                for group_id in (change.child_id, change.parent_id):
                    if group_id and group_id not in planned_groups:
                        raise UnknownEntityError(f"Unknown group: {group_id}")
            elif change.kind == "move_group":
                new_parent = change.new_parent_id or change.parent_id
                for group_id in (change.child_id, change.old_parent_id, new_parent):
                    if group_id and group_id not in planned_groups:
                        raise UnknownEntityError(f"Unknown group: {group_id}")
            elif change.kind in {
                "add_membership",
                "remove_membership",
                "retract_membership",
            }:
                if change.group_id and change.group_id not in planned_groups:
                    raise UnknownEntityError(f"Unknown group: {change.group_id}")
                if (
                    change.kind == "remove_membership"
                    and change.item_id
                    and change.item_id not in planned_items
                ):
                    raise UnknownEntityError(f"Unknown item: {change.item_id}")
            elif change.kind not in {
                "add_group",
                "add_item",
            }:
                raise ValueError(f"Unknown change kind: {change.kind}")

    def _add_parent_edge(
        self,
        child_id: str,
        parent_id: str,
        scope_id: str | None,
        effective_at: Any,
        order_id: str | None,
    ) -> ParentEdge:
        self._require_group(child_id)
        self._require_group(parent_id)
        if parent_id in self.parent_index.setdefault(child_id, set()):
            return next(
                edge
                for edge in reversed(self.edges)
                if edge.child_id == child_id
                and edge.parent_id == parent_id
                and edge.valid_to is None
            )
        edge = ParentEdge(
            id=self._new_id("edge"),
            child_id=child_id,
            parent_id=parent_id,
            scope_id=scope_id,
            valid_from=effective_at,
            valid_to=None,
            order_id=order_id,
        )
        self.edges.append(edge)
        self.parent_index[child_id].add(parent_id)
        self.child_index.setdefault(parent_id, set()).add(child_id)
        return edge

    def _close_parent_edge(
        self,
        child_id: str,
        parent_id: str,
        effective_at: Any,
    ) -> int:
        closed = 0
        for edge in self.edges:
            if edge.child_id == child_id and edge.parent_id == parent_id and edge.valid_to is None:
                edge.valid_to = effective_at
                closed += 1
        self.parent_index.get(child_id, set()).discard(parent_id)
        self.child_index.get(parent_id, set()).discard(child_id)
        return closed

    def _add_membership(
        self,
        item_id: str,
        group_id: str,
        scope_id: str | None,
        effective_at: Any,
        order_id: str | None,
    ) -> GroupMembership:
        self._require_item(item_id)
        self._require_group(group_id)
        if item_id in self.member_index.setdefault(group_id, set()):
            return next(
                membership
                for membership in reversed(self.memberships)
                if membership.item_id == item_id
                and membership.group_id == group_id
                and membership.valid_to is None
            )
        membership = GroupMembership(
            id=self._new_id("membership"),
            item_id=item_id,
            group_id=group_id,
            scope_id=scope_id,
            valid_from=effective_at,
            valid_to=None,
            order_id=order_id,
        )
        self.memberships.append(membership)
        self.member_index[group_id].add(item_id)
        return membership

    def _close_membership(self, item_id: str, group_id: str, effective_at: Any) -> int:
        closed = 0
        for membership in self.memberships:
            if (
                membership.item_id == item_id
                and membership.group_id == group_id
                and membership.valid_to is None
            ):
                membership.valid_to = effective_at
                closed += 1
        self.member_index.get(group_id, set()).discard(item_id)
        return closed

    def _apply_change(self, change: Change) -> None:
        if change.kind == "add_group":
            if not change.group_id:
                raise ValueError("add_group requires group_id")
            self.add_group(
                change.group_id,
                name=change.name,
                warehouse_id=change.scope_id or change.warehouse_id,
                effective_at=change.effective_at,
                metadata=change.metadata,
            )
        elif change.kind == "add_item":
            if not change.item_id:
                raise ValueError("add_item requires item_id")
            self.add_item(
                change.item_id,
                name=change.name,
                warehouse_id=change.warehouse_id or change.scope_id,
                metadata=change.metadata,
            )
        elif change.kind == "add_parent":
            if not change.child_id or not change.parent_id:
                raise ValueError("add_parent requires child_id and parent_id")
            self._add_parent_edge(
                change.child_id,
                change.parent_id,
                change.scope_id or self._change_scope(change),
                change.effective_at,
                change.order_id,
            )
        elif change.kind == "remove_parent":
            if not change.child_id or not change.parent_id:
                raise ValueError("remove_parent requires child_id and parent_id")
            self._close_parent_edge(change.child_id, change.parent_id, change.effective_at)
        elif change.kind == "move_group":
            if not change.child_id:
                raise ValueError("move_group requires child_id")
            old_parent = change.old_parent_id or change.parent_id
            new_parent = change.new_parent_id or change.parent_id
            if old_parent:
                self._close_parent_edge(change.child_id, old_parent, change.effective_at)
            if new_parent:
                self._add_parent_edge(
                    change.child_id,
                    new_parent,
                    change.scope_id or self._change_scope(change),
                    change.effective_at,
                    change.order_id,
                )
        elif change.kind == "add_membership":
            if not change.item_id or not change.group_id:
                raise ValueError("add_membership requires item_id and group_id")
            if change.item_id not in self.items:
                self.add_item(
                    change.item_id,
                    name=change.name,
                    warehouse_id=change.warehouse_id or change.scope_id,
                )
            self._add_membership(
                change.item_id,
                change.group_id,
                change.scope_id or self._change_scope(change),
                change.effective_at,
                change.order_id,
            )
        elif change.kind in {"remove_membership", "retract_membership"}:
            if not change.item_id or not change.group_id:
                raise ValueError("Membership withdrawal requires item_id/group_id")
            self._close_membership(change.item_id, change.group_id, change.effective_at)
        else:
            raise ValueError(f"Unknown change kind: {change.kind}")

    def _affected_groups(
        self,
        change: Change,
        before_view: GraphView,
        after_view: GraphView,
    ) -> set[str]:
        affected: set[str] = set()
        kind = change.kind

        if kind in {"add_parent", "remove_parent"}:
            child = change.child_id
            parent = change.parent_id
            if child:
                affected.add(child)
            if parent:
                view = before_view if kind == "remove_parent" else after_view
                affected.update(ancestor_closure(view, parent))
        elif kind == "move_group":
            child = change.child_id
            old_parent = change.old_parent_id or change.parent_id
            new_parent = change.new_parent_id or change.parent_id
            if child:
                affected.add(child)
            if old_parent:
                affected.update(ancestor_closure(before_view, old_parent))
            if new_parent:
                affected.update(ancestor_closure(after_view, new_parent))
        elif kind in {"add_membership", "remove_membership", "retract_membership"}:
            if change.group_id:
                affected.update(ancestor_closure(after_view, change.group_id))
        elif kind == "add_group" and change.group_id:
            affected.add(change.group_id)
        return affected

    @staticmethod
    def _path_signature(report: DataDict) -> tuple[tuple[str, tuple[tuple[str, ...], ...]], ...]:
        signature = []
        for item_id in report["item_ids"]:
            routes = tuple(tuple(route) for route in report["paths"].get(item_id, []))
            signature.append((item_id, routes))
        return tuple(signature)

    def _commit_changes(
        self,
        changes: Sequence[Change],
        *,
        round_id: str | None,
        scope_id: str | None,
    ) -> DataDict:
        self._validate_change_references(changes)
        for change in changes:
            if change.change_id is None:
                change.change_id = self._new_id("change")

        before_view = self.current_view()
        for change in changes:
            self._apply_change(change)
        self.version += 1
        if scope_id is not None:
            self.revisions[scope_id] = self.revisions.get(scope_id, 0) + 1
        after_view = self.current_view()

        candidate_groups: set[str] = set()
        for change in changes:
            candidate_groups.update(self._affected_groups(change, before_view, after_view))

        impacts: list[DataDict] = []
        aggregate_stats = QueryStats()
        changed_groups: list[str] = []
        affected_items: set[str] = set()

        for group_id in sorted(candidate_groups):
            before_stats = QueryStats()
            after_stats = QueryStats()
            before_report = collect_group_report(before_view, group_id, before_stats)
            after_report = collect_group_report(after_view, group_id, after_stats)
            aggregate_stats.add(before_stats)
            aggregate_stats.add(after_stats)

            before_items = set(before_report["item_ids"])
            after_items = set(after_report["item_ids"])
            added = [item_id for item_id in after_report["item_ids"] if item_id not in before_items]
            removed = [
                item_id for item_id in before_report["item_ids"] if item_id not in after_items
            ]
            paths_changed = self._path_signature(before_report) != self._path_signature(
                after_report
            )
            if added or removed or paths_changed:
                changed_groups.append(group_id)
            affected_items.update(after_items)

            impacts.append(
                DataDict(
                    group_id=group_id,
                    before_count=before_report["count"],
                    after_count=after_report["count"],
                    added_item_ids=added,
                    removed_item_ids=removed,
                    paths_changed=paths_changed,
                    before_paths=before_report["paths"],
                    after_paths=after_report["paths"],
                    query_stats=after_stats.to_dict(),
                )
            )

        receipt = DataDict(
            receipt_id=self._new_id("receipt"),
            round_id=round_id,
            status="committed",
            committed=True,
            scope_id=scope_id,
            version=self.version,
            scope_version=self.revisions.get(scope_id or "", 0),
            change_ids=[change.change_id for change in changes if change.change_id],
            order_ids=[change.order_id for change in changes if change.order_id is not None],
            affected_group_ids=sorted(candidate_groups),
            changed_group_ids=changed_groups,
            impacts=impacts,
            affected_item_ids=sorted(affected_items),
            issued_item_ids=sorted(affected_items),
            scan_stats=aggregate_stats.to_dict(),
        )
        self.receipts.append(receipt)
        return receipt

    def apply_changes(
        self,
        changes: Sequence[Change | dict[str, Any]],
        *,
        round_id: str | None = None,
        atomic: bool = True,
    ) -> DataDict:
        normalized = [coerce_change(change) for change in changes]
        if not normalized:
            return DataDict(
                receipt_id=self._new_id("receipt"),
                round_id=round_id,
                status="empty",
                committed=False,
                affected_group_ids=[],
                changed_group_ids=[],
                impacts=[],
                scan_stats=QueryStats().to_dict(),
            )
        if not atomic:
            return self.submit_round(normalized, round_id=round_id)

        self._validate_candidate(normalized)
        scopes = {self._change_scope(change) for change in normalized}
        scope_id = next(iter(scopes)) if len(scopes) == 1 else None
        return self._commit_changes(normalized, round_id=round_id, scope_id=scope_id)

    def submit_round(
        self,
        changes: Sequence[Change | dict[str, Any]],
        *,
        round_id: str | None = None,
    ) -> DataDict:
        normalized = [coerce_change(change) for change in changes]
        round_id = round_id or self._new_id("round")
        grouped: dict[str | None, list[Change]] = {}
        for change in normalized:
            grouped.setdefault(self._change_scope(change), []).append(change)

        committed_receipts: list[DataDict] = []
        rejected: list[DataDict] = []
        affected_groups: set[str] = set()
        changed_groups: set[str] = set()

        for scope_id, scope_changes in sorted(grouped.items(), key=lambda item: str(item[0])):
            cycle = find_cycle(self._candidate_parents(scope_changes))
            if cycle is not None:
                for change in scope_changes:
                    if change.change_id is None:
                        change.change_id = self._new_id("change")
                rejection = DataDict(
                    status="rejected",
                    committed=False,
                    round_id=round_id,
                    scope_id=scope_id,
                    reason="cycle_detected",
                    cycle=cycle,
                    change_ids=[change.change_id for change in scope_changes],
                    order_ids=[
                        change.order_id for change in scope_changes if change.order_id is not None
                    ],
                    preserved_scope_version=self.revisions.get(scope_id or "", 0),
                    message="Combined changes form a cycle; this scope remains on the previous version",
                )
                rejected.append(rejection)
                continue

            receipt = self._commit_changes(scope_changes, round_id=round_id, scope_id=scope_id)
            committed_receipts.append(receipt)
            affected_groups.update(receipt["affected_group_ids"])
            changed_groups.update(receipt["changed_group_ids"])

        if committed_receipts and not rejected:
            status = "committed"
        elif rejected and not committed_receipts:
            status = "rejected"
        else:
            status = "partially_committed"

        result = DataDict(
            round_id=round_id,
            status=status,
            committed=bool(committed_receipts),
            receipts=committed_receipts,
            committed_receipts=committed_receipts,
            rejected=rejected,
            affected_group_ids=sorted(affected_groups),
            changed_group_ids=sorted(changed_groups),
            change_ids=[change.change_id for change in normalized if change.change_id],
            order_ids=[change.order_id for change in normalized if change.order_id is not None],
        )
        self.rounds.append(result)
        return result


InventorySystem = InventoryHierarchy
InventoryLedger = InventoryHierarchy
InventoryReportEngine = InventoryHierarchy


def _assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _seed_recovery_initial(system: InventoryHierarchy, old_day: str) -> None:
    system.add_group("recovery", "回收", "wh-recycle", old_day)
    system.add_group("return_tag", "退货", "wh-recycle", old_day)
    system.add_group("inspection_tag", "待验", "wh-recycle", old_day)
    system.add_group("other_group", "无关分组", "wh-other", old_day)
    system.add_group("z_area", "无关库区", "wh-other", old_day)

    system.add_parent("return_tag", "recovery", scope_id="wh-recycle", effective_at=old_day)
    system.add_parent("inspection_tag", "recovery", scope_id="wh-recycle", effective_at=old_day)
    system.add_parent("z_area", "other_group", scope_id="wh-other", effective_at=old_day)

    system.attach_item("X", "return_tag", name="库存品 X", effective_at=old_day)
    system.attach_item("X", "inspection_tag", effective_at=old_day)
    system.attach_item("Y", "inspection_tag", name="独立品 Y", effective_at=old_day)
    system.attach_item("Z", "z_area", name="独立品 Z", effective_at=old_day)


def _check_main_timeline() -> DataDict:
    old_day = "2026-12-10"
    move_day = "2026-12-11"
    system = InventoryHierarchy()
    _seed_recovery_initial(system, old_day)

    old_recovery = system.report_group("recovery", old_day)
    old_daily = system.publish_daily_report(old_day, report_id="daily-2026-12-10")
    old_snapshot_recovery = old_daily["group_reports"]["recovery"]

    _assert_true(old_recovery["count"] == 2, "Old recovery count must be two goods")
    _assert_true(
        set(old_recovery["item_ids"]) == {"X", "Y"},
        "Old recovery must contain exactly X and Y",
    )
    x_routes = {tuple(route) for route in old_recovery["paths"]["X"]}
    _assert_true(
        x_routes
        == {
            ("return_tag", "recovery"),
            ("inspection_tag", "recovery"),
        },
        f"X must have both actual old routes, got {x_routes}",
    )
    _assert_true(
        old_daily["group_reports"]["return_tag"]["item_ids"] == ["X"],
        "Return child must find X",
    )
    _assert_true(
        set(old_daily["group_reports"]["inspection_tag"]["item_ids"]) == {"X", "Y"},
        "Inspection child must find X and Y",
    )
    _assert_true(
        old_snapshot_recovery["count"] == 2
        and set(old_snapshot_recovery["item_ids"]) == {"X", "Y"},
        "Published old daily report must preserve recovery subtotal",
    )

    move_receipt = system.apply_changes(
        [
            Change(
                kind="add_group",
                change_id="ch-new-recovery-group",
                group_id="new_recovery",
                name="新父组",
                scope_id="wh-recycle",
                effective_at=move_day,
                order_id="WO-MOVE-001",
            ),
            Change(
                kind="move_group",
                change_id="ch-move-inspection",
                child_id="inspection_tag",
                old_parent_id="recovery",
                new_parent_id="new_recovery",
                scope_id="wh-recycle",
                effective_at=move_day,
                order_id="WO-MOVE-001",
            ),
        ],
        round_id="round-move-001",
    )

    current_recovery = system.report_group("recovery")
    current_new = system.report_group("new_recovery")
    current_other = system.report_group("other_group")
    preserved_daily = system.get_daily_report(report_id="daily-2026-12-10")

    _assert_true(
        current_recovery["count"] == 1 and current_recovery["item_ids"] == ["X"],
        "Current recovery must retain only X through return tag",
    )
    _assert_true(
        current_recovery["paths"]["X"] == [["return_tag", "recovery"]],
        "Current recovery must point to the remaining return route",
    )
    _assert_true(
        current_new["count"] == 2 and set(current_new["item_ids"]) == {"X", "Y"},
        "New parent must query X and Y through moved inspection tag",
    )
    _assert_true(
        current_new["paths"]["X"] == [["inspection_tag", "new_recovery"]],
        "New parent route must use the moved inspection subgroup",
    )
    _assert_true(
        current_other["count"] == 1 and current_other["item_ids"] == ["Z"],
        "Unrelated Z grouping must remain unchanged",
    )
    _assert_true(
        preserved_daily["group_reports"]["recovery"]["count"] == 2
        and set(preserved_daily["group_reports"]["recovery"]["item_ids"]) == {"X", "Y"},
        "The original daily report must not be rewritten by the later move",
    )
    _assert_true(
        move_receipt["status"] == "committed",
        "Committed move receipt must succeed",
    )

    return DataDict(
        scenario="main_timeline",
        old_recovery=old_recovery,
        current_recovery=current_recovery,
        current_new_recovery=current_new,
        current_other=current_other,
        move_receipt=move_receipt,
        old_daily=preserved_daily,
    )


def _check_aborted_transaction() -> DataDict:
    old_day = "2026-12-10"
    move_day = "2026-12-11"
    system = InventoryHierarchy()
    _seed_recovery_initial(system, old_day)
    receipts_before_transaction = len(system.receipts)

    transaction = system.begin_transaction("TX-ABORT-001")
    transaction.add(
        Change(
            kind="add_group",
            group_id="new_recovery",
            name="新父组",
            scope_id="wh-recycle",
            effective_at=move_day,
            order_id="WO-ABORTED-001",
        )
    )
    transaction.add(
        Change(
            kind="move_group",
            child_id="inspection_tag",
            old_parent_id="recovery",
            new_parent_id="new_recovery",
            scope_id="wh-recycle",
            effective_at=move_day,
            order_id="WO-ABORTED-001",
        )
    )
    preview_recovery = transaction.preview_report("recovery")
    preview_new = transaction.preview_report("new_recovery")
    _assert_true(
        preview_recovery["count"] == 1,
        "Draft preview must show the complete proposed move",
    )
    _assert_true(preview_new["count"] == 2, "Draft preview new parent must contain X/Y")

    transaction.abort()
    official_recovery = system.report_group("recovery")

    _assert_true(transaction.status == "aborted", "Transaction must be aborted")
    _assert_true(
        "new_recovery" not in system.groups,
        "Aborted transaction must not leave the new parent group",
    )
    _assert_true(
        system.parent_index["inspection_tag"] == {"recovery"},
        "Inspection tag must remain attached only to old recovery",
    )
    _assert_true(
        official_recovery["count"] == 2 and set(official_recovery["item_ids"]) == {"X", "Y"},
        "Official recovery must still contain X and Y after abort",
    )
    _assert_true(
        {tuple(route) for route in official_recovery["paths"]["X"]}
        == {("return_tag", "recovery"), ("inspection_tag", "recovery")},
        "Official X must retain both old routes after abort",
    )
    _assert_true(
        len(system.receipts) == receipts_before_transaction,
        "Aborted draft must not create commit receipts",
    )
    _assert_true(
        all(receipt.get("round_id") != "TX-ABORT-001" for receipt in system.receipts),
        "No receipt may belong to the aborted transaction",
    )

    return DataDict(
        scenario="aborted_transaction",
        preview_recovery=preview_recovery,
        official_recovery=official_recovery,
        transaction_status=transaction.status,
    )


def _check_dag_paths_and_withdrawal() -> DataDict:
    system = InventoryHierarchy()
    system.add_group("area", "同一库区", "wh-dag")
    system.add_group("parent_one", "上级一", "wh-dag")
    system.add_group("parent_two", "上级二", "wh-dag")
    system.add_group("shared_group", "转交组", "wh-dag")
    system.add_parent("shared_group", "parent_one", scope_id="wh-dag")
    system.add_parent("shared_group", "parent_two", scope_id="wh-dag")
    system.add_parent("parent_one", "area", scope_id="wh-dag")
    system.add_parent("parent_two", "area", scope_id="wh-dag")
    system.attach_item("X", "shared_group", name="库存品 X")

    before_area = system.report_group("area")
    expected_routes = {
        ("shared_group", "parent_one", "area"),
        ("shared_group", "parent_two", "area"),
    }
    _assert_true(before_area["count"] == 1, "Converged area must count X once")
    _assert_true(
        {tuple(route) for route in before_area["paths"]["X"]} == expected_routes,
        "Both valid ancestor paths must be traceable to X",
    )

    withdrawal = system.remove_parent(
        "shared_group",
        "parent_one",
        scope_id="wh-dag",
        effective_at="2026-12-12",
        order_id="HIST-PATH-RETRACT",
    )
    after_area = system.report_group("area")
    remaining_paths = system.trace_item("X", "area")

    _assert_true(after_area["count"] == 1, "One surviving path must keep total at one")
    _assert_true(
        remaining_paths == [["shared_group", "parent_two", "area"]],
        "Review must point to the remaining actual path",
    )
    changed_area = next(impact for impact in withdrawal["impacts"] if impact["group_id"] == "area")
    _assert_true(changed_area["paths_changed"] is True, "Area path provenance changed")

    return DataDict(
        scenario="dag_paths",
        before=before_area,
        after=after_area,
        remaining_paths=remaining_paths,
        withdrawal_receipt=withdrawal,
    )


def _check_combined_cycle_and_unrelated_warehouse() -> DataDict:
    system = InventoryHierarchy()
    system.add_group("cycle_a", "循环甲组", "wh-cycle")
    system.add_group("cycle_b", "循环乙组", "wh-cycle")
    system.attach_item("X", "cycle_a", name="库存品 X")
    before_cycle_a = system.report_group("cycle_a")
    cycle_scope_version_before_round = system.revisions.get("wh-cycle", 0)

    round_receipt = system.submit_round(
        [
            Change(
                kind="add_parent",
                change_id="CO-1",
                order_id="CO-1",
                child_id="cycle_a",
                parent_id="cycle_b",
                scope_id="wh-cycle",
            ),
            Change(
                kind="add_parent",
                change_id="CO-2",
                order_id="CO-2",
                child_id="cycle_b",
                parent_id="cycle_a",
                scope_id="wh-cycle",
            ),
            Change(
                kind="add_group",
                change_id="OK-GROUP",
                group_id="ok_room",
                name="无关联库房",
                scope_id="wh-ok",
            ),
            Change(
                kind="add_item",
                change_id="OK-ITEM",
                item_id="OK1",
                name="正常更正货物",
                warehouse_id="wh-ok",
            ),
            Change(
                kind="add_membership",
                change_id="OK-MEMBERSHIP",
                item_id="OK1",
                group_id="ok_room",
                scope_id="wh-ok",
            ),
        ],
        round_id="ROUND-COMBINED-CYCLE",
    )

    _assert_true(
        round_receipt["status"] == "partially_committed",
        "Cyclic scope must reject while unrelated warehouse commits",
    )
    _assert_true(len(round_receipt["rejected"]) == 1, "Exactly one scope rejected")
    rejection = round_receipt["rejected"][0]
    _assert_true(rejection["reason"] == "cycle_detected", "Rejection reason is cycle")
    _assert_true(len(rejection["cycle"]) >= 3, "Cycle receipt must identify the loop")
    _assert_true(
        system.parent_index.get("cycle_a", set()) == set()
        and system.parent_index.get("cycle_b", set()) == set(),
        "Cyclic batch must leave related groups on old graph version",
    )
    after_cycle_a = system.report_group("cycle_a")
    _assert_true(
        after_cycle_a["count"] == before_cycle_a["count"] == 1
        and after_cycle_a["item_ids"] == ["X"],
        "Related goods must remain on the old version",
    )
    _assert_true(
        system.revisions.get("wh-cycle", 0) == cycle_scope_version_before_round,
        "Rejected cyclic scope must not advance its version",
    )
    ok_report = system.report_group("ok_room")
    _assert_true(
        ok_report["count"] == 1 and ok_report["item_ids"] == ["OK1"],
        "Unrelated warehouse correction must issue independently",
    )
    ok_receipt = round_receipt["committed_receipts"][0]
    _assert_true(
        ok_receipt["scope_id"] == "wh-ok" and "ok_room" in ok_receipt["affected_group_ids"],
        "Committed receipt must identify the unrelated affected room",
    )

    try:
        system.apply_changes(
            [
                Change(kind="add_parent", child_id="cycle_a", parent_id="cycle_b"),
                Change(kind="add_parent", child_id="cycle_b", parent_id="cycle_a"),
            ]
        )
    except CycleDetectedError as exc:
        _assert_true(exc.cycle is not None, "Atomic batch must expose cycle")
    else:
        raise AssertionError("Atomic combined cycle must raise CycleDetectedError")

    return DataDict(
        scenario="cycle_batch",
        round_receipt=round_receipt,
        cycle_a_after=after_cycle_a,
        ok_room=ok_report,
    )


def _seed_noise_labels(system: InventoryHierarchy, count: int) -> None:
    system.add_group("noise_root", "噪声根组", "wh-noise")
    for index in range(count):
        group_id = f"noise-label-{index:05d}"
        item_id = f"noise-item-{index:05d}"
        system.groups[group_id] = GroupRecord(
            id=group_id,
            name=f"无关标签 {index}",
            warehouse_id="wh-noise",
        )
        system.items[item_id] = ItemRecord(id=item_id, name=f"无关货物 {index}")
        system.edges.append(
            ParentEdge(
                id=f"edge-noise-{index:05d}",
                child_id=group_id,
                parent_id="noise_root",
                scope_id="wh-noise",
                valid_from=0,
                valid_to=None,
            )
        )
        system.memberships.append(
            GroupMembership(
                id=f"membership-noise-{index:05d}",
                item_id=item_id,
                group_id=group_id,
                scope_id="wh-noise",
                valid_from=0,
                valid_to=None,
            )
        )
        system.parent_index[group_id] = {"noise_root"}
        system.child_index.setdefault("noise_root", set()).add(group_id)
        system.member_index[group_id] = {item_id}


def _check_incremental_migration_receipt() -> DataDict:
    system = InventoryHierarchy()
    _seed_noise_labels(system, 5000)

    system.add_group("old_root", "旧父组", "wh-scale")
    system.add_group("new_root", "新父组", "wh-scale")
    system.add_group("migrate_tag", "迁移子组", "wh-scale")
    system.add_parent("migrate_tag", "old_root", scope_id="wh-scale")
    system.attach_item("TARGET", "migrate_tag", name="受迁移影响货物", scope_id="wh-scale")

    receipt = system.apply_changes(
        [
            Change(
                kind="move_group",
                change_id="MIGRATE-ONE-SUBGROUP",
                child_id="migrate_tag",
                old_parent_id="old_root",
                new_parent_id="new_root",
                scope_id="wh-scale",
                effective_at="2026-12-12",
                order_id="WO-SCALE-001",
            )
        ]
    )

    affected = set(receipt["affected_group_ids"])
    stats = receipt["scan_stats"]
    _assert_true(
        affected == {"migrate_tag", "old_root", "new_root"},
        f"Receipt must name only the real migration closure, got {sorted(affected)}",
    )
    _assert_true(
        all(not group_id.startswith("noise") for group_id in affected),
        "Thousands of unrelated labels must not appear in the receipt",
    )
    _assert_true(
        stats["groups_visited"] <= 12,
        f"Migration must traverse only affected groups, stats={stats}",
    )
    _assert_true(
        stats["membership_records_scanned"] <= 8,
        f"Migration must not reread unrelated goods, stats={stats}",
    )
    _assert_true(
        receipt["issued_item_ids"] == ["TARGET"],
        "The receipt must reconcile to the actual affected goods",
    )
    _assert_true(
        system.report_group("old_root")["item_ids"] == [],
        "Old root must lose migrated subgroup goods",
    )
    _assert_true(
        system.report_group("new_root")["item_ids"] == ["TARGET"],
        "New root must contain migrated subgroup goods",
    )
    noise_root = system.report_group("noise_root")
    _assert_true(noise_root["count"] == 5000, "Unrelated large fixture remains intact")

    return DataDict(
        scenario="incremental_receipt",
        receipt=receipt,
        noise_root_count=noise_root["count"],
    )


def build_narrative_demo() -> DataDict:
    main_timeline = _check_main_timeline()
    aborted_transaction = _check_aborted_transaction()
    dag_paths = _check_dag_paths_and_withdrawal()
    cycle_batch = _check_combined_cycle_and_unrelated_warehouse()
    incremental_receipt = _check_incremental_migration_receipt()
    return DataDict(
        passed=True,
        scenarios=[
            main_timeline["scenario"],
            aborted_transaction["scenario"],
            dag_paths["scenario"],
            cycle_batch["scenario"],
            incremental_receipt["scenario"],
        ],
        main_timeline=main_timeline,
        aborted_transaction=aborted_transaction,
        dag_paths=dag_paths,
        cycle_batch=cycle_batch,
        incremental_receipt=incremental_receipt,
    )


def run_narrative_self_check() -> DataDict:
    demo = build_narrative_demo()
    return DataDict(
        passed=True,
        message="All inventory hierarchy narrative invariants passed",
        scenarios=demo["scenarios"],
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Temporal deduplicated inventory hierarchy engine")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("selftest", help="Run the built-in narrative checks")
    subparsers.add_parser("demo", help="Run and summarize the narrative demo")
    args = parser.parse_args(argv)

    result = run_narrative_self_check()
    if args.command == "demo":
        result = build_narrative_demo()
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
