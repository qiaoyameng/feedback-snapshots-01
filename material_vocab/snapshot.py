"""Immutable, version-pinned vocabulary snapshots with alias-chain resolution.

A snapshot is a layer in a persistent-ish chain: the base layer owns the full
index; an errata-derived layer only stores the touched terms/edges. Lookups
walk newest layer first and apply explicit removals, so publishing a two-item
correction never copies the 100k-entry base and old batches keep holding their
own snapshot reference.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .data import coerce_explicit_edge, coerce_term, expand_entry_edges, make_normalizer
from .model import (
    DEFAULT_SOURCE_PREFERENCE,
    AliasEdge,
    Errata,
    ResolveCode,
    ResolveOutcome,
    Term,
    TermStatus,
)

_MAX_HOPS = 64


@dataclass(slots=True)
class _Layer:
    """One immutable index layer.

    For the base snapshot every index is complete. For a derived errata layer
    only overrides/deltas are populated; ``remove_edge_keys`` filters edges that
    older layers contributed for replaced terms.
    """

    terms: dict[str, Term] = field(default_factory=dict)
    canonical_index: dict[str, str] = field(default_factory=dict)
    term_aliases: dict[str, set[str]] = field(default_factory=dict)
    edges: dict[str, list[AliasEdge]] = field(default_factory=dict)
    removed_terms: frozenset[str] = frozenset()
    remove_edge_keys: frozenset[tuple[str, str | None]] = frozenset()
    wipe_aliases: frozenset[str] = frozenset()
    remove_canonicals: frozenset[str] = frozenset()
    touched_aliases: set[str] = field(default_factory=set)

    def add_edges(self, new_edges: Iterable[AliasEdge]) -> None:
        for edge in new_edges:
            self.edges.setdefault(edge.alias, []).append(edge)
            self.touched_aliases.add(edge.alias)
            if edge.owner is not None:
                self.term_aliases.setdefault(edge.owner, set()).add(edge.alias)


@dataclass(frozen=True, slots=True)
class GraphIssue:
    code: str
    alias: str
    message: str
    chain: tuple[str, ...] = ()
    cycle: tuple[str, ...] | None = None
    canonical_id: str | None = None


@dataclass(slots=True)
class GraphReport:
    """Whole-graph health report produced while organizing a version."""

    version_id: str
    alias_count: int = 0
    ok_count: int = 0
    code_counts: dict[str, int] = field(default_factory=dict)
    issues: list[GraphIssue] = field(default_factory=list)
    elapsed_seconds: float = 0.0

    @property
    def cycles(self) -> list[GraphIssue]:
        return [issue for issue in self.issues if issue.code == ResolveCode.CYCLE]

    @property
    def deprecated(self) -> list[GraphIssue]:
        return [issue for issue in self.issues if issue.code == ResolveCode.DEPRECATED]

    @property
    def void(self) -> list[GraphIssue]:
        return [issue for issue in self.issues if issue.code == ResolveCode.VOID]

    @property
    def broken(self) -> list[GraphIssue]:
        return [issue for issue in self.issues if issue.code in (ResolveCode.NOT_FOUND, ResolveCode.CHAIN_TOO_LONG)]

    def as_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "alias_count": self.alias_count,
            "ok_count": self.ok_count,
            "code_counts": dict(sorted(self.code_counts.items())),
            "issue_count": len(self.issues),
            "cycles": [issue.__dict__ for issue in self.cycles],
            "deprecated": [issue.__dict__ for issue in self.deprecated],
            "void": [issue.__dict__ for issue in self.void],
            "broken": [issue.__dict__ for issue in self.broken],
            "elapsed_seconds": round(self.elapsed_seconds, 6),
        }


class VocabSnapshot:
    """An immutable vocabulary version that batches pin for their lifetime."""

    def __init__(
        self,
        version_id: str,
        layer: _Layer,
        parent: VocabSnapshot | None = None,
        normalizer: Any = None,
        default_preference: Sequence[str] = DEFAULT_SOURCE_PREFERENCE,
    ) -> None:
        self.version_id = version_id
        self._layer = layer
        self._parent = parent
        self._normalizer = make_normalizer(normalizer)
        self.default_preference: tuple[str, ...] = tuple(default_preference)
        self._cache: dict[tuple[str, tuple[str, ...]], ResolveOutcome] = {}
        self._cache_lock = threading.Lock()
        self.cache_hits = 0
        self.cache_misses = 0

    # ------------------------------------------------------------------ build
    @classmethod
    def build(
        cls,
        version_id: str,
        entries: Iterable[Any],
        edges: Iterable[Any] | None = None,
        *,
        normalizer: Any = None,
        default_preference: Sequence[str] = DEFAULT_SOURCE_PREFERENCE,
    ) -> VocabSnapshot:
        """Build a complete flat snapshot from term entries and explicit edges."""
        normalizer_fn = make_normalizer(normalizer)
        layer = _Layer()
        for entry in entries:
            term = coerce_term(entry, normalizer_fn)
            layer.terms[term.term_id] = term
            layer.canonical_index[normalizer_fn(term.canonical)] = term.term_id
            layer.add_edges(expand_entry_edges(entry, term, normalizer_fn))
        if edges:
            layer.add_edges([coerce_explicit_edge(edge, normalizer_fn) for edge in edges])
        return cls(version_id, layer, parent=None, normalizer=normalizer_fn, default_preference=default_preference)

    def derive_errata(
        self,
        version_id: str,
        errata: Errata | Iterable[Any] | None = None,
        *,
        upsert_entries: Iterable[Any] = (),
        remove_term_ids: Iterable[str] = (),
        upsert_edges: Iterable[Any] = (),
        remove_aliases: Iterable[str] = (),
        remove_edge_keys: Iterable[tuple[str, str | None]] = (),
        default_preference: Sequence[str] | None = None,
    ) -> VocabSnapshot:
        """Derive a sparse new version from this snapshot via corrections."""
        if isinstance(errata, Errata):
            upsert_entries = errata.upsert_entries
            remove_term_ids = errata.remove_term_ids
            upsert_edges = errata.upsert_edges
            remove_aliases = errata.remove_aliases
            remove_edge_keys = errata.remove_edge_keys
        elif errata is not None:
            upsert_entries = tuple(errata)
        else:
            upsert_entries = tuple(upsert_entries)
            remove_term_ids = tuple(remove_term_ids)
            upsert_edges = tuple(upsert_edges)
            remove_aliases = tuple(remove_aliases)
            remove_edge_keys = tuple(remove_edge_keys)
        normalizer_fn = self._normalizer
        removed_term_ids = {str(tid) for tid in remove_term_ids}
        remove_canonicals: set[str] = set()
        remove_edge_key_set: set[tuple[str, str | None]] = {
            (normalizer_fn(str(alias)), owner if owner is None else str(owner))
            for alias, owner in remove_edge_keys
        }
        for term_id in removed_term_ids:
            previous = self.get_term(term_id)
            if previous is not None:
                remove_canonicals.add(normalizer_fn(previous.canonical))
            for old_alias in self.aliases_owned_by(term_id):
                remove_edge_key_set.add((old_alias, term_id))
        wipe_alias_set = {normalizer_fn(str(alias)) for alias in remove_aliases}
        layer = _Layer(
            removed_terms=frozenset(removed_term_ids),
            wipe_aliases=frozenset(wipe_alias_set),
            remove_edge_keys=frozenset(remove_edge_key_set),
            remove_canonicals=frozenset(remove_canonicals),
        )
        layer.touched_aliases.update(wipe_alias_set)
        layer.touched_aliases.update(alias for alias, _owner in remove_edge_key_set)
        for entry in upsert_entries:
            term = coerce_term(entry, normalizer_fn)
            previous = self.get_term(term.term_id)
            if previous is not None:
                old_canonical = normalizer_fn(previous.canonical)
                new_canonical = normalizer_fn(term.canonical)
                if old_canonical != new_canonical:
                    layer.remove_canonicals = layer.remove_canonicals | {old_canonical}
            layer.terms[term.term_id] = term
            layer.canonical_index[normalizer_fn(term.canonical)] = term.term_id
            layer.add_edges(expand_entry_edges(entry, term, normalizer_fn))
            for old_alias in self.aliases_owned_by(term.term_id):
                layer.remove_edge_keys = layer.remove_edge_keys | {(old_alias, term.term_id)}
                layer.touched_aliases.add(old_alias)
        for edge in upsert_edges:
            layer.add_edges([coerce_explicit_edge(edge, normalizer_fn)])
        return VocabSnapshot(
            version_id,
            layer,
            parent=self,
            normalizer=normalizer_fn,
            default_preference=self.default_preference if default_preference is None else tuple(default_preference),
        )

    # ------------------------------------------------------------- lookups
    def normalize(self, name: Any) -> str:
        return self._normalizer(str(name))

    def get_term(self, term_id: str) -> Term | None:
        snapshot: VocabSnapshot | None = self
        while snapshot is not None:
            if term_id in snapshot._layer.removed_terms:
                return None
            term = snapshot._layer.terms.get(term_id)
            if term is not None:
                return term
            snapshot = snapshot._parent
        return None

    def term_by_canonical(self, name: str) -> Term | None:
        normalized = self._normalizer(name)
        snapshot: VocabSnapshot | None = self
        while snapshot is not None:
            term_id = snapshot._layer.canonical_index.get(normalized)
            if term_id is not None:
                return self.get_term(term_id)
            if normalized in snapshot._layer.remove_canonicals:
                return None
            snapshot = snapshot._parent
        return None

    def aliases_owned_by(self, term_id: str) -> set[str]:
        aliases: set[str] = set()
        snapshot: VocabSnapshot | None = self
        while snapshot is not None:
            aliases.update(snapshot._layer.term_aliases.get(term_id, ()))
            snapshot = snapshot._parent
        return aliases

    def all_alias_keys(self) -> list[str]:
        keys: set[str] = set()
        snapshot: VocabSnapshot | None = self
        while snapshot is not None:
            keys.update(snapshot._layer.edges.keys())
            snapshot = snapshot._parent
        return sorted(keys)

    def _effective_edges(self, alias: str) -> list[AliasEdge]:
        layer = self._layer
        if alias not in layer.touched_aliases:
            if self._parent is not None:
                return self._parent._effective_edges(alias)
            return []
        candidates: list[AliasEdge] = []
        removed: set[tuple[str, str | None]] = set()
        snapshot: VocabSnapshot | None = self
        while snapshot is not None:
            current_layer = snapshot._layer
            for edge in current_layer.edges.get(alias, ()):
                if (edge.alias, edge.owner) in removed:
                    continue
                candidates.append(edge)
            removed.update(current_layer.remove_edge_keys)
            if alias in current_layer.wipe_aliases:
                break
            snapshot = snapshot._parent
        return candidates

    @staticmethod
    def _choose_edge(edges: Sequence[AliasEdge], preference: Sequence[str]) -> AliasEdge:
        rank = {source: index for index, source in enumerate(preference)}

        def sort_key(edge: AliasEdge) -> tuple[int, int, int]:
            return (rank.get(edge.source, len(preference)), -edge.priority, edge.seq)

        return min(edges, key=sort_key)

    def resolve(
        self,
        name: Any,
        source_preference: Sequence[str] | None = None,
        *,
        max_hops: int = _MAX_HOPS,
        counters: Any = None,
    ) -> ResolveOutcome:
        """Resolve one alias to its canonical term.

        Resolution is the only cross-row cacheable operation: the graph is
        version-global. Row-context checks live above this layer and always run.
        """
        preference = tuple(source_preference) if source_preference else self.default_preference
        queried = self._normalizer(str(name))
        cache_key = (queried, preference)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            if counters is not None:
                counters.cache_hits += 1
            return cached
        self.cache_misses += 1
        if counters is not None:
            counters.cache_misses += 1
        outcome = self._resolve_uncached(queried, preference, max_hops)
        with self._cache_lock:
            self._cache[cache_key] = outcome
        return outcome

    def _resolve_uncached(
        self,
        start: str,
        preference: tuple[str, ...],
        max_hops: int,
    ) -> ResolveOutcome:
        if not start:
            return ResolveOutcome(
                code=ResolveCode.ALIAS_MISSING,
                ok=False,
                queried=start,
                message="empty alias",
            )
        path: list[str] = []
        visited: dict[str, int] = {}
        current = start
        hops = 0
        while True:
            if current in visited:
                cycle = tuple(path[visited[current] :]) + (current,)
                return ResolveOutcome(
                    code=ResolveCode.CYCLE,
                    ok=False,
                    queried=start,
                    chain=tuple(path),
                    cycle=cycle,
                    hops=hops,
                    message=f"alias chain cycles back: {' -> '.join(cycle)}",
                )
            term = self.term_by_canonical(current)
            if term is not None:
                path.append(current)
                if term.status is TermStatus.DEPRECATED:
                    return ResolveOutcome(
                        code=ResolveCode.DEPRECATED,
                        ok=False,
                        queried=start,
                        chain=tuple(path),
                        canonical_id=term.term_id,
                        canonical_word=term.canonical,
                        term=term,
                        source=term.source,
                        hops=hops,
                        replacement=term.replacement,
                        message=(
                            f"term {term.term_id!r} ({term.canonical!r}) is deprecated"
                            + (f"; replacement: {term.replacement!r}" if term.replacement else "")
                        ),
                    )
                if term.status is TermStatus.VOID:
                    return ResolveOutcome(
                        code=ResolveCode.VOID,
                        ok=False,
                        queried=start,
                        chain=tuple(path),
                        canonical_id=term.term_id,
                        canonical_word=term.canonical,
                        term=term,
                        source=term.source,
                        hops=hops,
                        replacement=term.replacement,
                        message=(
                            f"term {term.term_id!r} ({term.canonical!r}) is void/obsolete"
                            + (f"; replacement: {term.replacement!r}" if term.replacement else "")
                        ),
                    )
                return ResolveOutcome(
                    code=ResolveCode.OK,
                    ok=True,
                    queried=start,
                    chain=tuple(path),
                    canonical_id=term.term_id,
                    canonical_word=term.canonical,
                    term=term,
                    source=term.source,
                    hops=hops,
                    message="ok",
                )
            edges = self._effective_edges(current)
            if not edges:
                path.append(current)
                return ResolveOutcome(
                    code=ResolveCode.NOT_FOUND,
                    ok=False,
                    queried=start,
                    chain=tuple(path),
                    hops=hops,
                    message=f"no vocabulary mapping for alias {current!r}",
                )
            winner = self._choose_edge(edges, preference)
            visited[current] = len(path)
            path.append(current)
            hops += 1
            if hops > max_hops:
                return ResolveOutcome(
                    code=ResolveCode.CHAIN_TOO_LONG,
                    ok=False,
                    queried=start,
                    chain=tuple(path),
                    hops=hops,
                    message=f"alias chain exceeds {max_hops} hops",
                )
            current = self._normalizer(winner.target)

    # --------------------------------------------------------- graph health
    def validate_graph(self, *, warm_cache: bool = True) -> GraphReport:
        started = time.perf_counter()
        report = GraphReport(version_id=self.version_id)
        for alias in self.all_alias_keys():
            report.alias_count += 1
            outcome = self.resolve(alias) if warm_cache else self._resolve_uncached(
                alias, self.default_preference, _MAX_HOPS
            )
            report.code_counts[outcome.code] = report.code_counts.get(outcome.code, 0) + 1
            if outcome.ok:
                report.ok_count += 1
                continue
            report.issues.append(
                GraphIssue(
                    code=outcome.code,
                    alias=alias,
                    message=outcome.message,
                    chain=outcome.chain,
                    cycle=outcome.cycle,
                    canonical_id=outcome.canonical_id,
                )
            )
        report.elapsed_seconds = time.perf_counter() - started
        return report

    # ------------------------------------------------------------ flattening
    def to_data(self) -> dict[str, list[dict[str, Any]]]:
        """Flatten the layered version into plain native-loader data."""
        terms: dict[str, Term] = {}
        removed: set[str] = set()
        snapshot: VocabSnapshot | None = self
        while snapshot is not None:
            removed.update(snapshot._layer.removed_terms)
            for term_id, term in snapshot._layer.terms.items():
                if term_id not in terms and term_id not in removed:
                    terms[term_id] = term
            snapshot = snapshot._parent
        edge_rows: list[dict[str, Any]] = []
        for alias in self.all_alias_keys():
            for edge in sorted(self._effective_edges(alias), key=lambda item: item.seq):
                edge_rows.append(
                    {
                        "alias": edge.alias,
                        "target": edge.target,
                        "source": edge.source,
                        "priority": edge.priority,
                        "owner": edge.owner,
                    }
                )
        term_rows = [
            {
                "term_id": term.term_id,
                "canonical": term.canonical,
                "status": term.status.value,
                "replacement": term.replacement,
                "source": term.source,
                "category": term.category,
                "metadata": dict(term.metadata),
            }
            for term in sorted(terms.values(), key=lambda item: item.term_id)
        ]
        return {"terms": term_rows, "edges": edge_rows}

    def cache_info(self) -> dict[str, int]:
        return {
            "entries": len(self._cache),
            "hits": self.cache_hits,
            "misses": self.cache_misses,
        }
