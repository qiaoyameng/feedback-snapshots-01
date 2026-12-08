"""Independent native loader used as the differential-parity oracle.

This implementation is deliberately straightforward: plain dictionaries, a
linear chain walk and no shared cache or layered snapshots. The optimized
:class:`~material_vocab.batch.BatchSession` must produce identical per-row
outcomes and error positions for the same version data.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .model import (
    CANDIDATE_ALIAS_KEYS,
    DEFAULT_SOURCE_PREFERENCE,
    coerce_source,
    coerce_status,
    default_priority,
)


def native_normalize(value: Any) -> str:
    return str(value)


def native_build_index(data: Mapping[str, Any], normalizer: Callable[[str], str] | None = None):
    """Build a flat index from raw ``{"terms": [...], "edges": [...]}`` data."""
    normalize = normalizer or native_normalize
    terms: dict[str, dict[str, Any]] = {}
    canonical_index: dict[str, str] = {}
    edges_by_alias: dict[str, list[dict[str, Any]]] = {}
    seq = 0

    for raw_term in data.get("terms", ()) or ():
        term_id = str(raw_term.get("term_id") or raw_term.get("id") or "").strip()
        if not term_id:
            continue
        canonical_raw = raw_term.get("canonical") or raw_term.get("name") or raw_term.get("word") or term_id
        canonical = str(canonical_raw)
        status = coerce_status(raw_term.get("status", "active"))
        source = coerce_source(raw_term.get("source", "common"))
        priority_value = raw_term.get("priority")
        priority = int(priority_value) if priority_value is not None else default_priority(source)
        terms[term_id] = {
            "term_id": term_id,
            "canonical": canonical,
            "status": status.value,
            "replacement": raw_term.get("replacement"),
            "source": source,
            "category": raw_term.get("category"),
        }
        canonical_index[normalize(canonical)] = term_id
        for raw_alias in raw_term.get("aliases", ()) or ():
            alias = normalize(str(raw_alias))
            if not alias:
                continue
            edges_by_alias.setdefault(alias, []).append(
                {
                    "alias": alias,
                    "target": normalize(canonical),
                    "source": source,
                    "priority": priority,
                    "owner": term_id,
                    "seq": seq,
                }
            )
            seq += 1

    for raw_edge in data.get("edges", ()) or ():
        alias = normalize(str(raw_edge.get("alias", "")))
        target = normalize(str(raw_edge.get("target", "")))
        if not alias or not target:
            continue
        source = coerce_source(raw_edge.get("source", "common"))
        priority_value = raw_edge.get("priority")
        priority = int(priority_value) if priority_value is not None else default_priority(source)
        owner = raw_edge.get("owner") or raw_edge.get("term_id")
        edges_by_alias.setdefault(alias, []).append(
            {
                "alias": alias,
                "target": target,
                "source": source,
                "priority": priority,
                "owner": str(owner) if owner is not None else None,
                "seq": seq,
            }
        )
        seq += 1

    return terms, canonical_index, edges_by_alias


def _choose(edges: Sequence[dict[str, Any]], preference: Sequence[str]) -> dict[str, Any]:
    rank = {source: index for index, source in enumerate(preference)}
    return min(
        edges,
        key=lambda edge: (
            rank.get(edge["source"], len(preference)),
            -edge["priority"],
            edge["seq"],
        ),
    )


def native_resolve(
    name: Any,
    data_or_index: Mapping[str, Any] | tuple[dict, dict, dict],
    preference: Sequence[str] = DEFAULT_SOURCE_PREFERENCE,
    *,
    max_hops: int = 64,
    normalizer: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Resolve one alias with the simple reference algorithm."""
    normalize = normalizer or native_normalize
    if isinstance(data_or_index, tuple):
        terms, canonical_index, edges_by_alias = data_or_index
    else:
        terms, canonical_index, edges_by_alias = native_build_index(data_or_index, normalizer)
    start = normalize(str(name))
    if not start:
        return {"code": "alias_missing", "ok": False, "queried": start, "chain": [], "cycle": None,
                "canonical_id": None, "canonical_word": None, "source": None, "hops": 0, "message": "empty alias"}
    path: list[str] = []
    visited: dict[str, int] = {}
    current = start
    hops = 0
    while True:
        if current in visited:
            cycle = tuple(path[visited[current] :]) + (current,)
            return {"code": "alias_cycle", "ok": False, "queried": start, "chain": tuple(path),
                    "cycle": cycle, "canonical_id": None, "canonical_word": None, "source": None,
                    "hops": hops, "message": f"alias chain cycles back: {' -> '.join(cycle)}"}
        term_id = canonical_index.get(current)
        term = terms.get(term_id) if term_id is not None else None
        if term is not None:
            path.append(current)
            if term["status"] == "deprecated":
                return {"code": "term_deprecated", "ok": False, "queried": start, "chain": tuple(path),
                        "cycle": None, "canonical_id": term["term_id"], "canonical_word": term["canonical"],
                        "source": term["source"], "hops": hops, "replacement": term["replacement"],
                        "message": f"term {term['term_id']!r} is deprecated"}
            if term["status"] == "void":
                return {"code": "term_void", "ok": False, "queried": start, "chain": tuple(path),
                        "cycle": None, "canonical_id": term["term_id"], "canonical_word": term["canonical"],
                        "source": term["source"], "hops": hops, "replacement": term["replacement"],
                        "message": f"term {term['term_id']!r} is void"}
            return {"code": "ok", "ok": True, "queried": start, "chain": tuple(path), "cycle": None,
                    "canonical_id": term["term_id"], "canonical_word": term["canonical"],
                    "source": term["source"], "hops": hops, "replacement": None, "message": "ok"}
        edges = edges_by_alias.get(current)
        if not edges:
            path.append(current)
            return {"code": "alias_not_found", "ok": False, "queried": start, "chain": tuple(path),
                    "cycle": None, "canonical_id": None, "canonical_word": None, "source": None,
                    "hops": hops, "message": f"no mapping for alias {current!r}"}
        winner = _choose(edges, preference)
        visited[current] = len(path)
        path.append(current)
        hops += 1
        if hops > max_hops:
            return {"code": "chain_too_long", "ok": False, "queried": start, "chain": tuple(path),
                    "cycle": None, "canonical_id": None, "canonical_word": None, "source": None,
                    "hops": hops, "message": "chain too long"}
        current = normalize(str(winner["target"]))


class NativeLoader:
    """Stateful native loader: build the flat index once, load many rows."""

    def __init__(
        self,
        data: Mapping[str, Any],
        *,
        preference: Sequence[str] = DEFAULT_SOURCE_PREFERENCE,
        alias_key: str | None = None,
        normalizer: Callable[[str], str] | None = None,
    ) -> None:
        self.data = data
        self.preference = tuple(preference)
        self.alias_key = alias_key
        self.normalizer = normalizer
        self.index = native_build_index(data, normalizer)

    def _extract(self, row: Mapping[str, Any]) -> str | None:
        if self.alias_key is not None:
            value = row.get(self.alias_key)
            return None if value is None else str(value)
        for key in CANDIDATE_ALIAS_KEYS:
            if key in row and row[key] is not None and str(row[key]) != "":
                return str(row[key])
        return None

    def load(self, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for row_index, row in enumerate(rows):
            alias = self._extract(row)
            if alias is None or alias == "":
                outcome = {"code": "alias_missing", "ok": False, "chain": (), "cycle": None,
                           "canonical_id": None, "message": "row has no alias value", "hops": 0}
            else:
                outcome = native_resolve(alias, self.index, self.preference, normalizer=self.normalizer)
            entry = {
                "row_index": row_index,
                "position": row_index + 1,
                "alias": alias,
                "ok": bool(outcome["ok"]),
                "code": outcome["code"],
                "canonical_id": outcome["canonical_id"],
                "chain": tuple(outcome["chain"]),
                "cycle": outcome["cycle"],
                "hops": outcome["hops"],
            }
            results.append(entry)
            if not outcome["ok"]:
                errors.append(
                    {
                        "row_index": row_index,
                        "position": row_index + 1,
                        "code": outcome["code"],
                        "message": outcome["message"],
                        "alias": alias,
                        "chain": tuple(outcome["chain"]),
                        "cycle": outcome["cycle"],
                        "canonical_id": outcome["canonical_id"],
                    }
                )
        return {"total": len(rows), "results": results, "errors": errors}


def native_load(
    rows: Sequence[Mapping[str, Any]],
    data: Mapping[str, Any],
    *,
    preference: Sequence[str] = DEFAULT_SOURCE_PREFERENCE,
    alias_key: str | None = None,
    normalizer: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Convenience functional native loader."""
    return NativeLoader(data, preference=preference, alias_key=alias_key, normalizer=normalizer).load(rows)
