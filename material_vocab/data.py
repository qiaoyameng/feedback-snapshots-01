"""Input coercion helpers shared by the engine and the native oracle."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from collections.abc import Mapping as MappingABC
from typing import Any

from .model import (
    AliasEdge,
    Term,
    coerce_source,
    coerce_status,
    default_priority,
    next_seq,
)

Normalizer = Callable[[str], str]


def identity_normalizer(value: str) -> str:
    return value


def strip_normalizer(value: str) -> str:
    return value.strip()


def make_normalizer(normalizer: Normalizer | None) -> Normalizer:
    return normalizer or identity_normalizer


def as_text(value: Any, normalizer: Normalizer) -> str:
    if value is None:
        return ""
    return normalizer(str(value))


def _get(data: MappingABC, *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def coerce_term(entry: Any, normalizer: Normalizer) -> Term:
    """Coerce a ``Term`` or a flexible dictionary into a frozen ``Term``."""
    if isinstance(entry, Term):
        return entry
    if not isinstance(entry, MappingABC):
        raise TypeError(f"vocabulary entry must be a Term or mapping, got {type(entry)!r}")
    term_id = str(_get(entry, "term_id", "id", "termId", "code", "物料编号") or "").strip()
    if not term_id:
        raise ValueError("vocabulary entry is missing a term_id/id")
    canonical_raw = _get(
        entry, "canonical", "canonical_name", "word", "name", "title", "term", "标准词", "标准名称", "品名",
        default=term_id,
    )
    canonical = str(canonical_raw)
    status = coerce_status(_get(entry, "status", "state", "lifecycle", "状态", "生命周期", "状态码"))
    replacement = _get(entry, "replacement", "replaces_with", "successor", "替代词", "替代", "替换")
    source = coerce_source(_get(entry, "source", "origin", "scope", "来源", "出处", "来源渠道"))
    category = _get(entry, "category", "material_category", "type", "分类", "类别", "物料分类")
    metadata = _get(entry, "metadata", "attrs", "attributes", "extra", default={}) or {}
    return Term(
        term_id=term_id,
        canonical=canonical,
        status=status,
        replacement=str(replacement) if replacement is not None else None,
        source=source,
        category=str(category) if category is not None else None,
        metadata=dict(metadata) if isinstance(metadata, dict) else {},
    )


def expand_entry_edges(
    entry: Any,
    term: Term,
    normalizer: Normalizer,
) -> tuple[AliasEdge, ...]:
    """Expand an entry's ``aliases`` list into owned directed edges."""
    if isinstance(entry, Term):
        aliases: Iterable[Any] = ()
        priority_override: Any = None
    else:
        aliases = _get(entry, "aliases", "alias_list", "synonyms", "alias", "别名", "别名列表", default=())
        priority_override = _get(entry, "priority", "weight")
    if isinstance(aliases, str):
        aliases = [aliases]
    priority = int(priority_override) if priority_override is not None else default_priority(term.source)
    target = normalizer(term.canonical)
    edges: list[AliasEdge] = []
    for raw_alias in aliases or ():
        alias = as_text(raw_alias, normalizer)
        if not alias:
            continue
        edges.append(
            AliasEdge(
                alias=alias,
                target=target,
                source=term.source,
                priority=priority,
                owner=term.term_id,
                seq=next_seq(),
            )
        )
    return tuple(edges)


def coerce_explicit_edge(edge: Any, normalizer: Normalizer, seq: int | None = None) -> AliasEdge:
    if isinstance(edge, AliasEdge):
        return AliasEdge(
            alias=normalizer(edge.alias),
            target=normalizer(edge.target),
            source=edge.source,
            priority=edge.priority,
            owner=edge.owner,
            seq=edge.seq,
        )
    if not isinstance(edge, MappingABC):
        raise TypeError(f"alias edge must be an AliasEdge or mapping, got {type(edge)!r}")
    alias = as_text(_get(edge, "alias", "from", "source_name", "别名"), normalizer)
    target = as_text(_get(edge, "target", "to", "destination", "目标", "指向"), normalizer)
    if not alias or not target:
        raise ValueError(f"alias edge requires both alias and target: {edge!r}")
    source = coerce_source(_get(edge, "source", "origin", "scope"))
    priority_value = _get(edge, "priority", "weight")
    priority = int(priority_value) if priority_value is not None else default_priority(source)
    owner = _get(edge, "owner", "term_id", "term")
    return AliasEdge(
        alias=alias,
        target=target,
        source=source,
        priority=priority,
        owner=str(owner) if owner is not None else None,
        seq=seq if seq is not None else next_seq(),
    )


def iter_mapping_rows(records: Any) -> Iterator[dict[str, Any]]:
    """Yield mapping rows, rejecting non-mapping records early."""
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise TypeError(f"row {index} must be a mapping, got {type(record)!r}")
        yield record
