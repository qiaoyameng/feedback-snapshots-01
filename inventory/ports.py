"""Read-port abstraction and the deterministic in-memory implementation.

The service depends only on :class:`ReadPort`, so the same consistency
orchestration runs against:

* :class:`InMemoryReadPort` — a deterministic MVCC test double with explicit
  snapshot versions, BSON byte metering and an emulation of MongoDB's
  unspecified ordering for equal sort keys;
* :class:`inventory.mongo_port.PyMongoReadPort` — the real PyMongo adapter
  backed by snapshot sessions and command monitoring.

The in-memory port is not a mock of the service: it implements versioned
visibility (a snapshot token sees exactly the committed state at that
version), stable vs unstable tie ordering, and real BSON encoding for the
byte accounting.
"""

from __future__ import annotations

import copy
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import bson
from inventory.contract import ByteReport, OpBytes, VersionToken
from inventory.errors import EvidenceReason, SnapshotVersionUnavailable
from inventory.spec import QuerySpec

if TYPE_CHECKING:
    from collections.abc import Callable

T = TypeVar("T")


@dataclass
class ReadResult(Generic[T]):
    """A port result together with the version evidence and byte counts."""

    value: T
    version: VersionToken
    bytes: OpBytes


@dataclass
class SnapshotHandle:
    """Opaque handle for one open consistent read view."""

    token: VersionToken | None = None
    closed: bool = False


@dataclass
class _MemorySnapshot(SnapshotHandle):
    pinned_sequence: int | None = None


class ReadPort(ABC):
    """The narrow read surface the inventory service depends on."""

    @abstractmethod
    def open_snapshot(self) -> SnapshotHandle:
        """Open a snapshot; the version is chosen when the first read runs."""

    @abstractmethod
    def open_version_snapshot(self, token: VersionToken) -> SnapshotHandle:
        """Open a snapshot pinned to a previously issued version token."""

    @abstractmethod
    def close_snapshot(self, handle: SnapshotHandle) -> None:
        """Release a snapshot handle."""

    @abstractmethod
    def exact_count(self, spec: QuerySpec, handle: SnapshotHandle) -> ReadResult[int]:
        """Count documents matching ``spec.filter`` inside the snapshot."""

    @abstractmethod
    def find_page(
        self, spec: QuerySpec, handle: SnapshotHandle
    ) -> ReadResult[list[dict[str, Any]]]:
        """Run one stable, projected page query inside the snapshot."""

    @abstractmethod
    def estimated_count(self) -> ReadResult[int]:
        """Return the unfiltered metadata-backed estimate (loose contract)."""

    @abstractmethod
    def legacy_count(self, query: dict[str, Any]) -> int:
        """Old integration count: live, unpinned and filtered."""

    @abstractmethod
    def legacy_find_all(
        self, query: dict[str, Any], sort: list[tuple[str, int]]
    ) -> ReadResult[list[dict[str, Any]]]:
        """Old integration whole-batch read: live, unpinned, full documents."""


def _matches_operator(actual: Any, operators: dict[str, Any]) -> bool:
    for operator, expected in operators.items():
        if operator == "$eq":
            if actual != expected:
                return False
        elif operator == "$ne":
            if actual == expected:
                return False
        elif operator == "$in":
            if actual not in expected:
                return False
        elif operator == "$nin":
            if actual in expected:
                return False
        elif operator == "$gt":
            if actual is None or not actual > expected:
                return False
        elif operator == "$gte":
            if actual is None or not actual >= expected:
                return False
        elif operator == "$lt":
            if actual is None or not actual < expected:
                return False
        elif operator == "$lte":
            if actual is None or not actual <= expected:
                return False
        else:  # pragma: no cover - defensive for unimplemented operators
            raise ValueError(f"unsupported filter operator: {operator}")
    return True


def match_filter(document: dict[str, Any], query: dict[str, Any]) -> bool:
    """Match a document against the small filter dialect used by inventory."""
    for key, expected in query.items():
        if key.startswith("$"):
            if key == "$and":
                if not all(match_filter(document, clause) for clause in expected):
                    return False
            elif key == "$or":
                if not any(match_filter(document, clause) for clause in expected):
                    return False
            else:  # pragma: no cover - top-level operators are not used
                raise ValueError(f"unsupported top-level operator: {key}")
            continue
        actual = document.get(key)
        if (
            isinstance(expected, dict)
            and expected
            and all(str(operator).startswith("$") for operator in expected)
        ):
            if not _matches_operator(actual, expected):
                return False
        elif actual != expected:
            return False
    return True


def _sort_key_value(value: Any) -> tuple[int, Any]:
    # Missing fields sort before present values in ascending order.
    if value is None:
        return (1, 0)
    return (0, value)


class InMemoryReadPort(ReadPort):
    """Versioned in-process read port with BSON byte metering.

    :param documents: optional initial product documents.
    :param unstable_tie_order: emulate the server's unspecified ordering for
        equal sort keys when no unique tiebreaker is present.
    :param tie_permuter: optional deterministic strategy used by the unstable
        emulation; receives the query label and one equal-key group in stable
        order and returns the group order observed by that execution.
    :param history_window: if set, issued sequence tokens older than
        ``current_version - history_window`` cannot be reopened (emulates
        snapshot history expiry such as ``SnapshotTooOld``).
    :param meter: optional accumulator that receives every :class:`OpBytes`.
    :param on_query: optional hook invoked after each query with its label;
        tests use it to inject concurrent writes between reads.
    """

    def __init__(
        self,
        documents: list[dict[str, Any]] | None = None,
        *,
        unstable_tie_order: bool = False,
        tie_permuter: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
        history_window: int | None = None,
        meter: ByteReport | None = None,
        on_query: Callable[[str], None] | None = None,
    ) -> None:
        self._records: dict[Any, dict[str, Any]] = {}
        self._doc_version: dict[Any, int] = {}
        self._deleted_version: dict[Any, int] = {}
        self._version = 0
        self.unstable_tie_order = unstable_tie_order
        self.tie_permuter = tie_permuter
        self.history_window = history_window
        self.meter = meter
        self.on_query = on_query
        if documents:
            self.insert_many(documents)

    # -- mutation / setup -------------------------------------------------

    @property
    def current_version(self) -> int:
        return self._version

    def insert_one(self, document: dict[str, Any]) -> Any:
        self._version += 1
        stored = copy.deepcopy(document)
        doc_id = stored["_id"]
        self._records[doc_id] = stored
        self._doc_version[doc_id] = self._version
        self._deleted_version.pop(doc_id, None)
        return doc_id

    def insert_many(self, documents: list[dict[str, Any]]) -> list[Any]:
        return [self.insert_one(document) for document in documents]

    def delete_many(self, query: dict[str, Any]) -> int:
        """Delete all currently visible documents matching ``query``."""
        matched = [
            doc_id
            for doc_id, document in self._records.items()
            if doc_id not in self._deleted_version and match_filter(document, query)
        ]
        for doc_id in matched:
            self._version += 1
            self._deleted_version[doc_id] = self._version
        return len(matched)

    # -- snapshot handles -------------------------------------------------

    def open_snapshot(self) -> SnapshotHandle:
        return _MemorySnapshot()

    def open_version_snapshot(self, token: VersionToken) -> SnapshotHandle:
        sequence = token.sequence
        if sequence is None and token.timestamp is not None:
            # The memory port numbers versions separately from BSON times.
            sequence = token.timestamp.time
        if sequence is None:
            raise SnapshotVersionUnavailable(
                EvidenceReason.UNKNOWN,
                "version token carries no memory sequence",
                operation="open_version_snapshot",
            )
        if sequence > self._version:
            raise SnapshotVersionUnavailable(
                EvidenceReason.UNKNOWN,
                f"issued version {sequence} is ahead of current version {self._version}",
                operation="open_version_snapshot",
            )
        if self.history_window is not None and sequence < self._version - self.history_window:
            raise SnapshotVersionUnavailable(
                EvidenceReason.SNAPSHOT_EXPIRED,
                f"snapshot version {sequence} is outside the retained history window "
                f"(current {self._version}, window {self.history_window})",
                code=246,
                operation="open_version_snapshot",
            )
        return _MemorySnapshot(pinned_sequence=sequence, token=token)

    def close_snapshot(self, handle: SnapshotHandle) -> None:
        handle.closed = True

    # -- visibility and execution ----------------------------------------

    def _visible(self, doc_id: Any, version: int) -> bool:
        if self._doc_version.get(doc_id, 0) > version:
            return False
        deleted_at = self._deleted_version.get(doc_id)
        return deleted_at is None or deleted_at > version

    def _resolve_version(self, handle: SnapshotHandle) -> tuple[int, VersionToken]:
        if handle.token is not None and handle.token.sequence is not None:
            return handle.token.sequence, handle.token
        memory_handle = handle if isinstance(handle, _MemorySnapshot) else None
        pinned = memory_handle.pinned_sequence if memory_handle is not None else None
        version = pinned if pinned is not None else self._version
        token = VersionToken(sequence=version, origin="memory-mvcc")
        handle.token = token
        if isinstance(handle, _MemorySnapshot):
            handle.pinned_sequence = version
        return version, token

    def _scan(self, query: dict[str, Any], version: int) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(document)
            for doc_id, document in self._records.items()
            if self._visible(doc_id, version) and match_filter(document, query)
        ]

    def _sort(
        self,
        documents: list[dict[str, Any]],
        sort: list[tuple[str, int]],
        *,
        label: str,
    ) -> list[dict[str, Any]]:
        if not sort:
            return documents
        ordered = documents
        for field_name, direction in reversed(sort):
            ordered = sorted(
                ordered,
                key=lambda document, field_name=field_name: _sort_key_value(
                    document.get(field_name)
                ),
                reverse=(direction == -1),
            )
        if self.unstable_tie_order and not any(field_name == "_id" for field_name, _ in sort):
            ordered = self._emulate_unstable_ties(ordered, sort, label=label)
        return ordered

    def _emulate_unstable_ties(
        self,
        ordered: list[dict[str, Any]],
        sort: list[tuple[str, int]],
        *,
        label: str,
    ) -> list[dict[str, Any]]:
        """Reproduce the server's unspecified order for equal sort keys.

        MongoDB does not guarantee the order of rows whose sort values are
        equal when no unique tiebreaker is supplied; different executions
        (and therefore different pages) may observe different orders, which
        can make page two repeat a page-one row.  The default emulation
        rotates each equal-key group by a deterministic seed derived from the
        query label so separate page executions differ; a ``tie_permuter``
        may force a specific pathological ordering for regression scenarios.
        """
        key_fields = [field_name for field_name, _ in sort]
        result: list[dict[str, Any]] = []
        index = 0
        while index < len(ordered):
            group_key = tuple(ordered[index].get(field_name) for field_name in key_fields)
            end = index + 1
            while (
                end < len(ordered)
                and tuple(ordered[end].get(field_name) for field_name in key_fields) == group_key
            ):
                end += 1
            group = ordered[index:end]
            if len(group) > 1:
                if self.tie_permuter is not None:
                    group = self.tie_permuter(label, group)
                else:
                    rotation = sum(ord(character) for character in label) % len(group)
                    group = group[rotation:] + group[:rotation]
            result.extend(group)
            index = end
        return result

    @staticmethod
    def _project(document: dict[str, Any], projection: dict[str, int] | None) -> dict[str, Any]:
        if not projection:
            return copy.deepcopy(document)
        return {
            key: copy.deepcopy(document[key])
            for key, include in projection.items()
            if include == 1 and key in document
        }

    def _meter_find(
        self,
        label: str,
        spec: QuerySpec,
        items: list[dict[str, Any]],
    ) -> OpBytes:
        request_bytes = len(bson.encode(spec.command_document()))
        decoded_bytes = sum(len(bson.encode(item)) for item in items)
        reply = {"ok": 1.0, "cursor": {"id": 0, "firstBatch": items}}
        response_bytes = len(bson.encode(reply))
        record = OpBytes(
            label=label,
            request_bytes=request_bytes,
            response_bytes=response_bytes,
            decoded_bytes=decoded_bytes,
            documents=len(items),
        )
        if self.meter is not None:
            self.meter.add(record)
        return record

    def _meter_count(self, label: str, query: dict[str, Any], count: int) -> OpBytes:
        request_bytes = len(bson.encode({"count": "products", "query": query}))
        response_bytes = len(bson.encode({"ok": 1.0, "n": count}))
        record = OpBytes(
            label=label,
            request_bytes=request_bytes,
            response_bytes=response_bytes,
            decoded_bytes=0,
            documents=0,
        )
        if self.meter is not None:
            self.meter.add(record)
        return record

    def _fire_hook(self, label: str) -> None:
        if self.on_query is not None:
            self.on_query(label)

    # -- ReadPort implementation -----------------------------------------

    def exact_count(self, spec: QuerySpec, handle: SnapshotHandle) -> ReadResult[int]:
        version, token = self._resolve_version(handle)
        count = len(self._scan(spec.filter, version))
        record = self._meter_count(spec.label, spec.filter, count)
        self._fire_hook(spec.label)
        return ReadResult(value=count, version=token, bytes=record)

    def find_page(
        self, spec: QuerySpec, handle: SnapshotHandle
    ) -> ReadResult[list[dict[str, Any]]]:
        version, token = self._resolve_version(handle)
        rows = self._scan(spec.filter, version)
        ordered = self._sort(rows, spec.sort, label=spec.label)
        page_rows = (
            ordered[spec.skip : spec.skip + spec.limit] if spec.limit else ordered[spec.skip :]
        )
        items = [self._project(row, spec.projection) for row in page_rows]
        record = self._meter_find(spec.label, spec, items)
        self._fire_hook(spec.label)
        return ReadResult(value=items, version=token, bytes=record)

    def estimated_count(self) -> ReadResult[int]:
        count = sum(1 for doc_id in self._records if doc_id not in self._deleted_version)
        token = VersionToken(sequence=self._version, origin="memory-mvcc")
        record = OpBytes(
            label="estimated-document-count",
            request_bytes=len(bson.encode({"estimatedDocumentCount": "products"})),
            response_bytes=len(bson.encode({"ok": 1.0, "n": count})),
        )
        if self.meter is not None:
            self.meter.add(record)
        return ReadResult(value=count, version=token, bytes=record)

    def legacy_count(self, query: dict[str, Any]) -> int:
        count = len(self._scan(query, self._version))
        self._fire_hook("legacy-count")
        return count

    def legacy_find_all(
        self, query: dict[str, Any], sort: list[tuple[str, int]]
    ) -> ReadResult[list[dict[str, Any]]]:
        rows = self._scan(query, self._version)
        ordered = self._sort(rows, sort, label="legacy-full-scan")
        items = [copy.deepcopy(row) for row in ordered]
        spec = QuerySpec(label="legacy-full-scan", filter=query, sort=sort)
        record = self._meter_find("legacy-full-scan", spec, items)
        self._fire_hook("legacy-full-scan")
        return ReadResult(value=items, version=VersionToken(sequence=self._version), bytes=record)


__all__ = ["InMemoryReadPort", "ReadPort", "ReadResult", "SnapshotHandle"]
