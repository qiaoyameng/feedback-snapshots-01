"""Batch regex extraction with mutation-aware node serialization reuse.

The delivery-catalog workload selects many XML points with Parsel and then
runs several regular expressions over each selected node's serialized
markup, reading attributes and raw text.  Calling ``Selector.re`` once per
rule serializes every node again for every rule and every verification
round, even though most nodes are unchanged.

:class:`BatchReader` is the opt-in batch entry.  It preserves the exact
``re``/``re_first`` grouping and ``replace_entities`` behavior of the native
per-selector calls, because both paths delegate to
:func:`parsel.utils.extract_regex` and use the same serialization helper as
:meth:`parsel.Selector.get`.  Each underlying lxml node is serialized at most
once per cache generation, and several Selectors pointing at the same node
share that serialization.

Cached text is validated with a structural signature before reuse, so tree
corrections made through :meth:`parsel.Selector.drop` or
:meth:`parsel.Selector.remove_namespaces` (or directly with lxml) cause only
the nodes whose serialized representation actually changed to be
re-serialized.  Nodes in unaffected catalogs, including a second root that
happens to contain identical markup, keep their cached results and their own
source/order evidence.

Existing single ``Selector`` and ``SelectorList`` calls do not need any
batch configuration and are not affected by this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, overload

from lxml import etree

from .selector import Selector
from .utils import extract_regex

if TYPE_CHECKING:
    from re import Pattern

__all__ = [
    "Batch",
    "BatchExtractor",
    "BatchMatch",
    "BatchReader",
    "BatchReport",
    "BatchRule",
    "BatchSelector",
    "CacheStats",
    "NodeTextCache",
    "SerializationCache",
    "batch_extract_rules",
    "batch_re",
    "batch_re_first",
]


def _node_signature(node: etree._Element) -> tuple[Any, ...]:
    """Build a cheap structural fingerprint of *node*'s serialization.

    The fingerprint covers everything that
    ``etree.tostring(node, encoding="unicode", with_tail=False)`` emits: the
    tag in Clark notation (which includes the namespace URI), attribute
    names and values in storage order, the in-scope namespace map, the
    node text and the recursively fingerprinted children together with their
    tails.  The node's own tail is excluded, matching ``Selector.get``.
    """
    return (
        node.tag,
        tuple(node.attrib.items()),
        tuple(node.nsmap.items()),
        node.text,
        tuple((_node_signature(child), child.tail) for child in node),
    )


@dataclass(frozen=True, slots=True)
class CacheStats:
    """Snapshot of a :class:`NodeTextCache` counters."""

    entries: int
    native_serializations: int
    cache_hits: int


@dataclass(slots=True)
class _CacheEntry:
    text: str
    signature: tuple[Any, ...]
    hits: int = 0


class NodeTextCache:
    """Cache serialized selector text keyed by the underlying lxml node.

    The cache is keyed by the lxml element itself (lxml proxies compare and
    hash by the underlying C node, so different ``Selector`` objects and
    fresh XPath results for the same node share one entry) plus the
    selector type, which selects the ``xml``/``html`` serialization method.

    Entries are revalidated with :func:`_node_signature` on every access; a
    mismatch means the tree was corrected and the node is serialized again.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[etree._Element, str], _CacheEntry] = {}
        self.native_serializations = 0
        self.cache_hits = 0

    def text_for(self, selector: Selector) -> str:
        """Return the native ``Selector.get()`` text for *selector*.

        Element nodes go through the signature-validated cache.  Scalar
        roots produced by ``text()``/attribute/value XPath results are
        immutable snapshots and are serialized through the native helper on
        every call, exactly as a standalone ``Selector.re`` would.
        """
        root = selector.root
        if not isinstance(root, etree._Element):
            # Scalar roots produced by ``text()``/attribute/value XPath
            # results are immutable snapshots; read them through the native
            # getter on every call, exactly as a standalone ``Selector.re``.
            value = selector.get()
            return value if isinstance(value, str) else str(value)

        key = (root, selector.type)
        signature = _node_signature(root)
        entry = self._entries.get(key)
        if entry is not None and entry.signature == signature:
            entry.hits += 1
            self.cache_hits += 1
            return entry.text

        text = selector.get()
        if not isinstance(text, str):
            text = str(text)
        self._entries[key] = _CacheEntry(text=text, signature=signature)
        self.native_serializations += 1
        return text

    def clear(self) -> None:
        """Drop all cached text and entries (counters are kept)."""
        self._entries.clear()

    def stats(self) -> CacheStats:
        """Return the current cache counters and entry count."""
        return CacheStats(
            entries=len(self._entries),
            native_serializations=self.native_serializations,
            cache_hits=self.cache_hits,
        )

    def __len__(self) -> int:
        return len(self._entries)


#: Alias for callers that prefer the serialization-cache terminology.
SerializationCache = NodeTextCache


@dataclass(frozen=True, slots=True)
class BatchRule:
    """One named regex rule evaluated by :meth:`BatchReader.read_rules`.

    ``replace_entities`` follows the same default and semantics as
    :meth:`Selector.re`.
    """

    name: str
    pattern: str | Pattern[str]
    replace_entities: bool = True


@dataclass(frozen=True, slots=True)
class BatchMatch:
    """One extracted string together with its original-node evidence.

    ``target_index`` is the position of the source ``Selector`` in the batch
    and ``match_index`` is the position of this value inside that selector's
    ``re()`` result list.  ``selector`` and ``node`` reference the exact
    Parsel selector and lxml node the match came from, and ``markup`` is the
    serialized node text the regex was applied to.  ``source`` is the
    optional label supplied for the target (for example a catalog id).
    """

    value: str
    target_index: int
    match_index: int
    selector: Selector
    node: Any
    markup: str
    source: str | None = None
    rule: str | Pattern[str] | None = None
    replace_entities: bool = True


@dataclass(frozen=True, slots=True)
class BatchReport:
    """Results of :meth:`BatchReader.read_rules`, keyed by rule name."""

    values: Mapping[str, list[str]]
    matches: Mapping[str, list[BatchMatch]]

    def __getitem__(self, name: str) -> list[str]:
        return self.values[name]

    def evidence(self, name: str) -> list[BatchMatch]:
        """Return the provenance records for rule *name*."""
        return self.matches[name]


def _normalize_labels(
    labels: Sequence[str | None] | Mapping[int, str | None] | None,
    count: int,
) -> list[str | None]:
    if labels is None:
        return [None] * count
    if isinstance(labels, Mapping):
        return [labels.get(index) for index in range(count)]
    normalized = tuple(labels)
    if len(normalized) != count:
        raise ValueError(
            f"Expected {count} labels for {count} batch targets, got {len(normalized)}"
        )
    return list(normalized)


class BatchReader:
    """Ordered, caching batch entry for a sequence of :class:`~parsel.Selector`.

    The order of targets is preserved exactly: :meth:`re` returns the
    flattened per-selector matches in input order, just like
    ``SelectorList.re``.  Several targets may wrap the same lxml node; they
    share one serialization while still contributing their own result
    positions and evidence.

    The reader keeps its cache across calls, so an already issued batch can
    be re-checked after the underlying tree is corrected; changed nodes are
    detected through their structural signature and re-serialized, while
    stable nodes are reused.
    """

    def __init__(
        self,
        selectors: Selector | Iterable[Selector],
        *,
        labels: Sequence[str | None] | Mapping[int, str | None] | None = None,
        cache: NodeTextCache | None = None,
    ) -> None:
        if isinstance(selectors, Selector):
            selectors = [selectors]
        self._selectors: list[Selector] = list(selectors)
        self._labels = _normalize_labels(labels, len(self._selectors))
        self._cache = cache if cache is not None else NodeTextCache()

    @property
    def selectors(self) -> tuple[Selector, ...]:
        """The batch targets in their original order."""
        return tuple(self._selectors)

    @property
    def labels(self) -> tuple[str | None, ...]:
        """The optional source labels aligned with :attr:`selectors`."""
        return tuple(self._labels)

    @property
    def cache(self) -> NodeTextCache:
        """The serialization cache used by this batch."""
        return self._cache

    def stats(self) -> CacheStats:
        """Return serialization/hit counters for the underlying cache."""
        return self._cache.stats()

    def clear_cache(self) -> None:
        """Forget all cached node text; the next read serializes again."""
        self._cache.clear()

    def _extract(
        self,
        selector: Selector,
        regex: str | Pattern[str],
        replace_entities: bool,
    ) -> list[str]:
        markup = self._cache.text_for(selector)
        return extract_regex(regex, markup, replace_entities=replace_entities)

    def re(
        self,
        regex: str | Pattern[str],
        replace_entities: bool = True,
    ) -> list[str]:
        """Return all regex matches across the targets, flattened in order.

        Equivalent to ``SelectorList(self.selectors).re(regex,
        replace_entities=replace_entities)``, but node serializations are
        cached and reused across rules and re-checks.  Group handling
        (named ``extract`` group, numbered groups, group-less full match)
        and entity replacement are identical to the native calls.
        """
        results: list[str] = []
        for selector in self._selectors:
            results.extend(self._extract(selector, regex, replace_entities))
        return results

    #: Semantic alias for re-running a previously issued batch after a
    #: tree correction ("re-check the batch").
    recheck = re

    @overload
    def re_first(
        self,
        regex: str | Pattern[str],
        default: None = None,
        replace_entities: bool = True,
    ) -> str | None:
        pass

    @overload
    def re_first(
        self,
        regex: str | Pattern[str],
        default: str,
        replace_entities: bool = True,
    ) -> str:
        pass

    def re_first(
        self,
        regex: str | Pattern[str],
        default: str | None = None,
        replace_entities: bool = True,
    ) -> str | None:
        """Return the first match across targets in order.

        Targets are evaluated lazily and evaluation stops at the first
        non-empty extraction, mirroring ``SelectorList.re_first``.  A match
        hit in an earlier target therefore returns immediately even if a
        later target is an inaccessible or otherwise unreadable node.
        """
        for selector in self._selectors:
            for value in self._extract(selector, regex, replace_entities):
                return value
        return default

    def matches(
        self,
        regex: str | Pattern[str],
        replace_entities: bool = True,
    ) -> list[BatchMatch]:
        """Like :meth:`re`, but return :class:`BatchMatch` evidence records.

        Records follow the same flattening and ordering as :meth:`re` and
        each keeps the exact source selector, lxml node and serialized
        markup, so equal codes coming from different catalogs stay tied to
        their own source and position.
        """
        records: list[BatchMatch] = []
        for target_index, selector in enumerate(self._selectors):
            markup = self._cache.text_for(selector)
            values = extract_regex(regex, markup, replace_entities=replace_entities)
            for match_index, value in enumerate(values):
                records.append(
                    BatchMatch(
                        value=value,
                        target_index=target_index,
                        match_index=match_index,
                        selector=selector,
                        node=selector.root,
                        markup=markup,
                        source=self._labels[target_index],
                        rule=regex,
                        replace_entities=replace_entities,
                    )
                )
        return records

    def read_rules(self, rules: Iterable[BatchRule]) -> BatchReport:
        """Evaluate several named rules over the same batch.

        Each node is serialized at most once for the whole rule set (and
        reused on later calls), while every rule keeps its own regex and
        ``replace_entities`` setting.
        """
        rule_tuple = tuple(rules)
        values: dict[str, list[str]] = {}
        evidence: dict[str, list[BatchMatch]] = {}
        for rule in rule_tuple:
            rule_matches = self.matches(
                rule.pattern, replace_entities=rule.replace_entities
            )
            evidence[rule.name] = rule_matches
            values[rule.name] = [match.value for match in rule_matches]
        return BatchReport(values=values, matches=evidence)

    def __len__(self) -> int:
        return len(self._selectors)

    def __iter__(self) -> Iterator[Selector]:
        return iter(self._selectors)


#: Descriptive alias for the batch extraction entry point.
BatchExtractor = BatchReader

#: Short alias for a read batch.
Batch = BatchReader

#: Alias emphasizing that the batch wraps Parsel selectors.
BatchSelector = BatchReader


def batch_re(
    selectors: Iterable[Selector],
    regex: str | Pattern[str],
    replace_entities: bool = True,
    *,
    labels: Sequence[str | None] | Mapping[int, str | None] | None = None,
    cache: NodeTextCache | None = None,
) -> list[str]:
    """Run :meth:`BatchReader.re` without explicitly constructing a reader."""
    return BatchReader(selectors, labels=labels, cache=cache).re(
        regex, replace_entities=replace_entities
    )


@overload
def batch_re_first(
    selectors: Iterable[Selector],
    regex: str | Pattern[str],
    default: None = None,
    replace_entities: bool = True,
    *,
    labels: Sequence[str | None] | Mapping[int, str | None] | None = None,
    cache: NodeTextCache | None = None,
) -> str | None:
    pass


@overload
def batch_re_first(
    selectors: Iterable[Selector],
    regex: str | Pattern[str],
    default: str,
    replace_entities: bool = True,
    *,
    labels: Sequence[str | None] | Mapping[int, str | None] | None = None,
    cache: NodeTextCache | None = None,
) -> str:
    pass


def batch_re_first(
    selectors: Iterable[Selector],
    regex: str | Pattern[str],
    default: str | None = None,
    replace_entities: bool = True,
    *,
    labels: Sequence[str | None] | Mapping[int, str | None] | None = None,
    cache: NodeTextCache | None = None,
) -> str | None:
    """Run :meth:`BatchReader.re_first` without constructing a reader."""
    return BatchReader(selectors, labels=labels, cache=cache).re_first(
        regex, default=default, replace_entities=replace_entities
    )


def batch_extract_rules(
    selectors: Iterable[Selector],
    rules: Iterable[BatchRule],
    *,
    labels: Sequence[str | None] | Mapping[int, str | None] | None = None,
    cache: NodeTextCache | None = None,
) -> BatchReport:
    """Run :meth:`BatchReader.read_rules` without constructing a reader."""
    return BatchReader(selectors, labels=labels, cache=cache).read_rules(rules)
