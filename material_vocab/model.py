"""Immutable domain model for the versioned material vocabulary."""

from __future__ import annotations

import enum
import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

SEQ_COUNTER = itertools.count()


def next_seq() -> int:
    """Process-wide monotonic tie-break order for alias edges."""
    return next(SEQ_COUNTER)


DEFAULT_SOURCE_PREFERENCE: tuple[str, ...] = ("factory", "oem", "common")

SOURCE_PRIORITY: dict[str, int] = {"factory": 100, "oem": 50, "common": 0}

_STATUS_ALIASES: dict[str, str] = {
    "active": "active",
    "ok": "active",
    "valid": "active",
    "current": "active",
    "有效": "active",
    "现行": "active",
    "正常": "active",
    "deprecated": "deprecated",
    "depreciated": "deprecated",
    "已作废": "deprecated",
    "作废": "deprecated",
    "废弃": "deprecated",
    "过时": "deprecated",
    "obsolete": "deprecated",
    "void": "void",
    "invalid": "void",
    "已废止": "void",
    "废止": "void",
    "停用": "void",
}

_SOURCE_ALIASES: dict[str, str] = {
    "oem": "oem",
    "original": "oem",
    "original_manufacturer": "oem",
    "原厂": "oem",
    "原厂厂": "oem",
    "厂家": "oem",
    "factory": "factory",
    "plant": "factory",
    "works": "factory",
    "mill": "factory",
    "厂里": "factory",
    "厂内": "factory",
    "本厂": "factory",
    "工厂": "factory",
    "厂里覆盖": "factory",
    "common": "common",
    "public": "common",
    "shared": "common",
    "通用": "common",
    "公共": "common",
    "共享": "common",
}


class TermStatus(str, enum.Enum):
    """Lifecycle status of a canonical vocabulary term."""

    ACTIVE = "active"
    DEPRECATED = "deprecated"
    VOID = "void"

    @property
    def usable(self) -> bool:
        return self is TermStatus.ACTIVE


class Source(str, enum.Enum):
    """Origin layer of a vocabulary binding."""

    OEM = "oem"
    FACTORY = "factory"
    COMMON = "common"


class ResolveCode:
    """Stable machine-readable codes for alias resolution outcomes."""

    OK = "ok"
    ALIAS_MISSING = "alias_missing"
    NOT_FOUND = "alias_not_found"
    DEPRECATED = "term_deprecated"
    VOID = "term_void"
    CYCLE = "alias_cycle"
    CHAIN_TOO_LONG = "chain_too_long"


class RowErrorCode:
    """Error codes that can be attached to an original incoming row."""

    ALIAS_MISSING = ResolveCode.ALIAS_MISSING
    NOT_FOUND = ResolveCode.NOT_FOUND
    DEPRECATED = ResolveCode.DEPRECATED
    VOID = ResolveCode.VOID
    CYCLE = ResolveCode.CYCLE
    CHAIN_TOO_LONG = ResolveCode.CHAIN_TOO_LONG
    CONTEXT_FAILED = "context_check_failed"
    VALIDATOR_ERROR = "context_validator_error"
    CALLBACK_ERROR = "callback_error"
    BATCH_CANCELLED = "batch_cancelled"


def coerce_status(value: Any) -> TermStatus:
    if isinstance(value, TermStatus):
        return value
    text = str(value or "active").strip().lower()
    mapped = _STATUS_ALIASES.get(text)
    if mapped is None:
        return TermStatus.ACTIVE
    return TermStatus(mapped)


def coerce_source(value: Any) -> str:
    if value is None:
        return Source.COMMON.value
    if isinstance(value, Source):
        return value.value
    text = str(value).strip().lower()
    return _SOURCE_ALIASES.get(text, text)


def default_priority(source: str) -> int:
    return SOURCE_PRIORITY.get(source, 0)


@dataclass(frozen=True, slots=True)
class Term:
    """A canonical material word inside one vocabulary version."""

    term_id: str
    canonical: str
    status: TermStatus = TermStatus.ACTIVE
    replacement: str | None = None
    source: str = Source.COMMON.value
    category: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AliasEdge:
    """One directed edge ``alias -> target`` in the alias chain graph."""

    alias: str
    target: str
    source: str = Source.COMMON.value
    priority: int = 0
    owner: str | None = None
    seq: int = 0


@dataclass(frozen=True, slots=True)
class ResolveOutcome:
    """Result of walking an alias chain inside one pinned snapshot."""

    code: str
    ok: bool
    queried: str
    chain: tuple[str, ...] = ()
    canonical_id: str | None = None
    canonical_word: str | None = None
    term: Term | None = None
    source: str | None = None
    hops: int = 0
    cycle: tuple[str, ...] | None = None
    replacement: str | None = None
    message: str = ""

    @property
    def error_code(self) -> str | None:
        return None if self.ok else self.code


@dataclass(frozen=True, slots=True)
class ContextViolation:
    """A failure of a row-context dependent check."""

    rule: str
    code: str
    message: str
    field: str | None = None


@dataclass(frozen=True, slots=True)
class RowError:
    """An error anchored at the original position of an incoming row."""

    row_index: int
    position: int
    code: str
    message: str
    version_id: str
    alias: str | None = None
    field: str | None = None
    chain: tuple[str, ...] = ()
    cycle: tuple[str, ...] | None = None
    canonical_id: str | None = None
    replacement: str | None = None
    rule: str | None = None
    raw: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "position": self.position,
            "code": self.code,
            "message": self.message,
            "version_id": self.version_id,
            "alias": self.alias,
            "field": self.field,
            "chain": list(self.chain),
            "cycle": list(self.cycle) if self.cycle is not None else None,
            "canonical_id": self.canonical_id,
            "replacement": self.replacement,
            "rule": self.rule,
        }


@dataclass(slots=True)
class RowResult:
    """The full processing result for one original row, never re-ordered."""

    row_index: int
    position: int
    raw: Mapping[str, Any]
    alias: str | None
    alias_field: str | None
    outcome: ResolveOutcome | None = None
    errors: list[RowError] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and self.outcome is not None and self.outcome.ok

    @property
    def canonical(self) -> Term | None:
        return self.outcome.term if self.outcome is not None else None

    @property
    def canonical_id(self) -> str | None:
        return self.outcome.canonical_id if self.outcome is not None else None


@dataclass(slots=True)
class ProcessingStats:
    """Observable counters for one batch load."""

    batch_id: str = ""
    version_id: str = ""
    rows_seen: int = 0
    rows_succeeded: int = 0
    rows_failed: int = 0
    resolutions_ok: int = 0
    hops_total: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    context_checks: int = 0
    context_violations: int = 0
    callback_calls: int = 0
    callback_errors: int = 0
    elapsed_seconds: float = 0.0
    cancelled: bool = False
    cancel_after_index: int | None = None

    @property
    def throughput_rows_per_second(self) -> float:
        if self.elapsed_seconds <= 0:
            return 0.0
        return self.rows_seen / self.elapsed_seconds

    @property
    def cache_hit_ratio(self) -> float:
        total = self.cache_hits + self.cache_misses
        return self.cache_hits / total if total else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "version_id": self.version_id,
            "rows_seen": self.rows_seen,
            "rows_succeeded": self.rows_succeeded,
            "rows_failed": self.rows_failed,
            "resolutions_ok": self.resolutions_ok,
            "chain_hops_total": self.hops_total,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cache_hit_ratio": round(self.cache_hit_ratio, 4),
            "context_checks": self.context_checks,
            "context_violations": self.context_violations,
            "callback_calls": self.callback_calls,
            "callback_errors": self.callback_errors,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "throughput_rows_per_second": round(self.throughput_rows_per_second, 2),
            "cancelled": self.cancelled,
            "cancel_after_index": self.cancel_after_index,
        }


@dataclass(frozen=True, slots=True)
class Errata:
    """A sparse vocabulary correction: only the touched entries/edges.

    ``upsert_entries`` accepts ``Term`` instances or plain dictionaries using the
    same keys as ``VocabSnapshot.build`` entries. The other fields express
    removals that must not be carried into the derived version.
    """

    upsert_entries: Sequence[Any] = ()
    remove_term_ids: Sequence[str] = ()
    upsert_edges: Sequence[Any] = ()
    remove_aliases: Sequence[str] = ()
    remove_edge_keys: Sequence[tuple[str, str]] = ()


CANDIDATE_ALIAS_KEYS: tuple[str, ...] = (
    "alias",
    "Alias",
    "ALIAS",
    "alias_name",
    "material_alias",
    "material_name",
    "material",
    "part_name",
    "part",
    "name",
    "word",
    "term",
    "material_code",
    "品名",
    "物料名称",
    "物料名",
    "物料",
    "别名",
    "别名名称",
    "来件名称",
    "名称",
)
