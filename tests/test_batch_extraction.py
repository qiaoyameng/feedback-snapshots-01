"""Tests for :mod:`parsel.batch` and the fixed local delivery-catalog check.

Besides the focused unit tests, this module contains a deterministic,
realistic-size XML delivery catalog and a scenario runner that verifies
matching results and original-node evidence under different read orders and
counts actual native ``lxml.etree.tostring`` calls.

Run the full report directly (no pytest needed)::

    .venv/bin/python tests/test_batch_extraction.py

The report covers the three required cases:

* a point deleted with Parsel ``drop()`` followed by reading the parent
  through a second selector alias of the same node;
* two roots containing a point whose serialization is identical
  ("cross-root same text"), keeping separate sources and order;
* one regex rule run with ``replace_entities=True`` and another with
  ``replace_entities=False`` over the same cached node.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest
from lxml import etree

from parsel import Selector
from parsel.batch import (
    BatchMatch,
    BatchReader,
    BatchRule,
    NodeTextCache,
    batch_extract_rules,
    batch_re,
    batch_re_first,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

NAMESPACES = {"d": "urn:gsb:delivery"}

CODE_CHILD = re.compile(r"<(?:[\w.-]+:)?code>([^<]+)</(?:[\w.-]+:)?code>")
CODE_ATTR = re.compile(r'<(?:[\w.-]+:)?point\b[^>]*\bcode="([^"]+)"')
NAME_TEXT = re.compile(r"<(?:[\w.-]+:)?name>(.*?)</(?:[\w.-]+:)?name>")
NOTE_TEXT = re.compile(r"<(?:[\w.-]+:)?note>(.*?)</(?:[\w.-]+:)?note>")
SEQUENCE = re.compile(r"<code>(P-A-\d{5})</code>")

ENTITY_HTML_BODY = """<script>{"foo":"bar &amp; &quot;baz&quot;"}</script>"""

ENTITY_XML_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<!DOCTYPE d [<!ENTITY custom "CUSTOM-VALUE">]>'
    '<delivery><point code="E1">'
    "<note>amp=&amp; lt=&lt; quot=&quot; custom=&custom; end</note>"
    "</point></delivery>"
)

DUP_MARKUP = (
    '<point code="DUP-001" kind="mirror">'
    "<name>Shared Depot DUP-001</name>"
    "<code>DUP-001</code>"
    "<region>Mirror</region>"
    "<note>Identical markup in both roots</note>"
    "</point>"
)


@contextmanager
def count_native_tostring() -> Iterator[dict[str, int]]:
    """Count calls to the native ``lxml.etree.tostring`` entry point."""
    counter = {"calls": 0}
    original_tostring = etree.tostring

    def counting_tostring(*args: Any, **kwargs: Any) -> Any:
        counter["calls"] += 1
        return original_tostring(*args, **kwargs)

    etree.tostring = counting_tostring  # type: ignore[assignment]
    try:
        yield counter
    finally:
        etree.tostring = original_tostring  # type: ignore[assignment]


def _catalog_with_points(point_count: int) -> str:
    points = "\n".join(
        f'    <point code="P-{index:02d}"><code>P-{index:02d}</code></point>'
        for index in range(1, point_count + 1)
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<delivery>\n"
        '  <catalog id="CAT-A">\n'
        f"{points}\n"
        "  </catalog>\n"
        '  <catalog id="CAT-B">'
        '<point code="OTHER"><code>OTHER</code></point></catalog>\n'
        "</delivery>"
    )


def test_batch_re_and_re_first_match_native_calls() -> None:
    selector = Selector(
        text=(
            "<catalogs>"
            '<catalog id="A"><point code="P001">'
            "<name>Alpha &amp; Co</name><code>P001</code></point>"
            '<point code="P002"><name>Beta</name><code>P002</code></point>'
            "</catalog>"
            '<catalog id="B"><point code="P001">'
            "<name>Alpha Plain</name><code>P001</code></point>"
            "</catalog></catalogs>"
        ),
        type="xml",
    )
    points = selector.xpath("//point")
    reader = BatchReader(points)

    patterns: list[str | re.Pattern[str]] = [
        r"<code>(P\d+)</code>",
        r'<point[^>]*code="([^"]+)"',
        r'code="(P)(\d+)"',
        r"P\d{3}",
        r"(?P<extract>P\d{3})",
        r"(?P<extract>ZZZ)",
        re.compile(r"<name>(.*?)</name>"),
    ]
    for pattern in patterns:
        assert reader.re(pattern) == points.re(pattern)
        assert reader.re_first(pattern) == points.re_first(pattern)
        assert reader.re_first(pattern, default="missing") == points.re_first(
            pattern, default="missing"
        )

    assert reader.re_first(r"NO-MATCH") is None
    assert reader.re_first(r"NO-MATCH", default="fallback") == "fallback"

    single = BatchReader(points[0])
    assert single.re(r"<code>(P\d+)</code>") == points[0].re(r"<code>(P\d+)</code>")
    assert single.re_first(r"<code>(P\d+)</code>") == points[0].re_first(
        r"<code>(P\d+)</code>"
    )


def test_entity_switch_matches_native_for_both_rules() -> None:
    html_selector = Selector(text=ENTITY_HTML_BODY)
    scripts = html_selector.xpath("//script")
    pattern = re.compile(r'{"foo":(.*)}')

    batch = BatchReader(scripts)
    expected_on = '"bar &amp; "baz""'
    expected_off = '"bar &amp; &quot;baz&quot;"'

    assert batch.re(pattern, replace_entities=True) == [expected_on]
    assert batch.re(pattern, replace_entities=False) == [expected_off]
    assert batch.re_first(pattern, replace_entities=True) == expected_on
    assert batch.re_first(pattern, replace_entities=False) == expected_off

    assert batch.re(pattern, replace_entities=True) == scripts.re(
        pattern, replace_entities=True
    )
    assert batch.re(pattern, replace_entities=False) == scripts.re(
        pattern, replace_entities=False
    )
    assert expected_on != expected_off
    assert "&quot;" not in expected_on
    assert "&quot;" in expected_off

    xml_selector = Selector(text=ENTITY_XML_BODY, type="xml")
    xml_point = xml_selector.xpath("//point")[0]
    note_pattern = re.compile(r"<note>(.*)</note>")
    xml_batch = BatchReader(xml_point)
    assert xml_batch.re(note_pattern, replace_entities=True) == xml_point.re(
        note_pattern, replace_entities=True
    )
    assert xml_batch.re(note_pattern, replace_entities=False) == xml_point.re(
        note_pattern, replace_entities=False
    )
    assert xml_batch.re(note_pattern, replace_entities=True) != xml_batch.re(
        note_pattern, replace_entities=False
    )


def test_several_selectors_same_node_serialize_once() -> None:
    selector = Selector(text=_catalog_with_points(4), type="xml")
    first_point = selector.xpath("//catalog[@id='CAT-A']/point")[0]
    aliases = [
        first_point,
        selector.xpath("//catalog[@id='CAT-A']/point")[0],
        selector.css("catalog#CAT-A point")[0],
    ]
    reader = BatchReader(aliases)

    with count_native_tostring() as counter:
        codes = reader.re(CODE_CHILD)
        attrs = reader.re(CODE_ATTR)
    assert counter["calls"] == 1
    assert reader.stats().native_serializations == 1
    assert len(reader.cache) == 1
    assert codes == ["P-01", "P-01", "P-01"]
    assert attrs == ["P-01", "P-01", "P-01"]

    with count_native_tostring() as second_window:
        reader.re(CODE_CHILD)
    assert second_window["calls"] == 0
    assert reader.stats().cache_hits >= 3


def test_distinct_nodes_with_identical_serialization_keep_evidence() -> None:
    root_a = Selector(
        text=f'<delivery><catalog id="A-SHARED">{DUP_MARKUP}</catalog></delivery>',
        type="xml",
    )
    root_c = Selector(
        text=f'<delivery><catalog id="C-COPY">{DUP_MARKUP}</catalog></delivery>',
        type="xml",
    )
    dup_a = root_a.xpath("//point")[0]
    dup_c = root_c.xpath("//point")[0]

    assert dup_a.get() == dup_c.get()
    assert dup_a.root is not dup_c.root

    labels = ["root-A/A-SHARED", "root-C/C-COPY"]
    reader = BatchReader([dup_a, dup_c], labels=labels)

    with count_native_tostring() as counter:
        records = reader.matches(CODE_CHILD)
    assert counter["calls"] == 2
    assert len(records) == 2

    assert [record.value for record in records] == ["DUP-001", "DUP-001"]
    assert [record.source for record in records] == labels
    assert [record.target_index for record in records] == [0, 1]
    assert records[0].node is dup_a.root
    assert records[1].node is dup_c.root
    assert records[0].selector is dup_a
    assert records[1].selector is dup_c
    assert records[0].markup == records[1].markup == DUP_MARKUP

    with count_native_tostring() as reread:
        reader.matches(CODE_CHILD)
    assert reread["calls"] == 0

    assert reader.re(CODE_CHILD) == [
        value for target in (dup_a, dup_c) for value in target.re(CODE_CHILD)
    ]


def test_drop_then_read_parent_through_alias_and_siblings() -> None:
    selector = Selector(text=_catalog_with_points(8), type="xml")
    short_sequence = re.compile(r"<code>(P-\d{2})</code>")
    catalog = selector.xpath("//catalog[@id='CAT-A']")[0]
    catalog_alias = selector.xpath("/delivery/catalog[1]")[0]
    siblings = selector.xpath("//catalog[@id='CAT-A']/point")
    other_catalog = selector.xpath("//catalog[@id='CAT-B']")[0]

    parent_batch = BatchReader([catalog, catalog_alias], labels=["primary", "alias"])
    sibling_batch = BatchReader(list(siblings))
    other_batch = BatchReader([other_catalog])

    expected_sequence = [f"P-{index:02d}" for index in range(1, 9)]
    before_parent = parent_batch.re(short_sequence)
    assert before_parent == expected_sequence + expected_sequence
    assert parent_batch.stats().native_serializations == 1

    sibling_before = sibling_batch.re(short_sequence)
    assert sibling_before == expected_sequence

    victim = siblings[3]
    assert victim.re(short_sequence) == ["P-04"]
    victim.drop()

    # The already issued old batch is still re-checkable and picks up the
    # changed parent sequence through both aliases.
    after_parent = parent_batch.re(short_sequence)
    surviving = [f"P-{index:02d}" for index in range(1, 9) if index != 4]
    assert after_parent == surviving + surviving
    assert "P-04" not in after_parent
    assert parent_batch.stats().native_serializations == 2

    with count_native_tostring() as stable_window:
        assert parent_batch.re(short_sequence) == surviving + surviving
    assert stable_window["calls"] == 0
    assert parent_batch.stats().native_serializations == 2

    # Held sibling point nodes keep their own (with_tail=False) serialization;
    # the dropped point remains readable as a detached node, matching native.
    with count_native_tostring() as sibling_window:
        sibling_after = sibling_batch.re(short_sequence)
    assert sibling_window["calls"] == 0
    assert sibling_after == sibling_before

    assert other_batch.re(CODE_CHILD) == ["OTHER"]
    with count_native_tostring() as other_window:
        assert other_batch.re(CODE_CHILD) == ["OTHER"]
    assert other_window["calls"] == 0


def test_remove_namespaces_only_revalidates_affected_subtree() -> None:
    selector = Selector(
        text=(
            '<delivery xmlns:d="urn:gsb:delivery">'
            '<d:catalog id="NS-CAT">'
            '<d:point code="N1"><d:code>N1</d:code></d:point>'
            '<d:point code="N2"><d:code>N2</d:code></d:point>'
            "</d:catalog>"
            '<catalog id="PLAIN-CAT">'
            '<point code="P1"><code>P1</code></point>'
            "</catalog></delivery>"
        ),
        type="xml",
    )
    ns_catalog = selector.xpath("//d:catalog[@id='NS-CAT']", namespaces=NAMESPACES)[0]
    ns_points = selector.xpath(
        "//d:catalog[@id='NS-CAT']/d:point", namespaces=NAMESPACES
    )
    plain_point = selector.xpath("//catalog[@id='PLAIN-CAT']/point")[0]

    reader = BatchReader([*list(ns_points), plain_point])
    assert reader.re(CODE_CHILD) == ["N1", "N2", "P1"]
    assert reader.stats().native_serializations == 3

    ns_catalog.remove_namespaces()

    with count_native_tostring() as window:
        refreshed = reader.re(CODE_CHILD)
    assert window["calls"] == 2
    assert refreshed == ["N1", "N2", "P1"]
    assert refreshed == [
        value
        for target in [*list(ns_points), plain_point]
        for value in target.re(CODE_CHILD)
    ]

    with count_native_tostring() as stable:
        reader.re(CODE_CHILD)
    assert stable["calls"] == 0

    parent_reader = BatchReader([ns_catalog])
    assert parent_reader.re(CODE_CHILD) == ["N1", "N2"]


def test_mutation_in_one_root_leaves_shared_cache_other_root() -> None:
    namespaced_root = Selector(
        text=(
            '<?xml version="1.0"?>'
            '<d:delivery xmlns:d="urn:gsb:delivery">'
            '<d:catalog id="NS"><d:point code="N1">'
            "<d:code>N1</d:code></d:point></d:catalog></d:delivery>"
        ),
        type="xml",
    )
    plain_root = Selector(
        text=f"<delivery><catalog>{DUP_MARKUP}</catalog></delivery>",
        type="xml",
    )
    ns_catalog = namespaced_root.xpath("//d:catalog[@id='NS']", namespaces=NAMESPACES)[
        0
    ]
    ns_point = namespaced_root.xpath("//d:point", namespaces=NAMESPACES)[0]
    other_point = plain_root.xpath("//point")[0]

    cache = NodeTextCache()
    ns_reader = BatchReader([ns_point], cache=cache)
    other_reader = BatchReader([other_point], cache=cache)

    assert ns_reader.re(CODE_CHILD) == ["N1"]
    assert other_reader.re(CODE_CHILD) == ["DUP-001"]
    assert cache.stats().native_serializations == 2

    ns_catalog.remove_namespaces()

    with count_native_tostring() as ns_window:
        assert ns_reader.re(CODE_CHILD) == ["N1"]
    assert ns_window["calls"] == 1

    with count_native_tostring() as other_window:
        assert other_reader.re(CODE_CHILD) == ["DUP-001"]
    assert other_window["calls"] == 0
    assert cache.stats().native_serializations == 3


class _UnreadableTail:
    """Target whose node access fails, mimicking an inaccessible tail entry."""

    type = "xml"

    def __init__(self) -> None:
        self.accessed = False

    @property
    def root(self) -> Any:
        self.accessed = True
        raise RuntimeError("tail node is inaccessible")


def test_re_first_returns_before_inaccessible_tail() -> None:
    good = Selector(text="<root><code>FOUND-1</code></root>", type="xml").xpath(
        "//code"
    )[0]
    tail = _UnreadableTail()
    reader = BatchReader([good, tail])  # type: ignore[list-item]

    assert reader.re_first(r"<code>(FOUND-\d+)</code>") == "FOUND-1"
    assert tail.accessed is False

    with pytest.raises(RuntimeError, match="inaccessible"):
        BatchReader([good, tail]).re_first(r"NOT-PRESENT")  # type: ignore[list-item]
    assert tail.accessed is True

    text_tail = Selector(
        text="<root><code>FOUND-1</code><tail>trailing</tail></root>",
        type="xml",
    ).xpath("//code/text()")[0]
    assert isinstance(text_tail.root, str)
    assert BatchReader([good, text_tail]).re_first(r"FOUND-\d+") == "FOUND-1"


def test_functional_entry_points_and_shared_cache() -> None:
    selector = Selector(text=_catalog_with_points(5), type="xml")
    points = selector.xpath("//catalog[@id='CAT-A']/point")

    assert batch_re(points, CODE_CHILD) == points.re(CODE_CHILD)
    assert batch_re_first(points, CODE_CHILD, default="none") == (
        points.re_first(CODE_CHILD, default="none")
    )
    report = batch_extract_rules(
        points, [BatchRule("codes", CODE_CHILD), BatchRule("attrs", CODE_ATTR)]
    )
    assert report["codes"] == points.re(CODE_CHILD)
    assert report["attrs"] == points.re(CODE_ATTR)
    code_evidence = report.evidence("codes")
    assert [match.value for match in code_evidence] == report["codes"]
    assert all(match.selector is points[match.target_index] for match in code_evidence)

    cache = NodeTextCache()
    first_reader = BatchReader(points[:3], cache=cache)
    second_reader = BatchReader(points[:3], cache=cache)
    first_reader.re(CODE_CHILD)
    second_reader.re(CODE_CHILD)
    assert cache.stats().native_serializations == 3


def test_labels_length_must_match_targets() -> None:
    selector = Selector(text="<root><a/></root>", type="xml")
    with pytest.raises(ValueError, match="labels"):
        BatchReader([selector.xpath("//a")[0]], labels=["only-one", "extra"])


def test_clear_cache_forces_reserialization() -> None:
    selector = Selector(text=_catalog_with_points(2), type="xml")
    reader = BatchReader(selector.xpath("//catalog[@id='CAT-A']/point"))
    reader.re(CODE_CHILD)
    assert reader.stats().native_serializations == 2

    reader.clear_cache()
    assert len(reader.cache) == 0
    with count_native_tostring() as window:
        reader.re(CODE_CHILD)
    assert window["calls"] == 2
    assert reader.stats().native_serializations == 4


# ---------------------------------------------------------------------------
# Fixed local example at realistic delivery-catalog size
# ---------------------------------------------------------------------------

CAT_A_COUNT = 1500
CAT_B_COUNT = 800
CAT_NS_COUNT = 500

CATALOG_RULES = [
    BatchRule("code_attr", CODE_ATTR),
    BatchRule("name_text", NAME_TEXT),
    BatchRule("note_text", NOTE_TEXT),
]


def _plain_point(index: int, prefix: str) -> str:
    code = f"{prefix}-{index:05d}"
    return (
        f'    <point code="{code}" kind="depot">'
        f"<name>Delivery point {code}</name>"
        f"<code>{code}</code>"
        f"<region>Region {index % 12}</region>"
        f"<note>Handover open &amp; verified #{index}</note>"
        f"</point>"
    )


def _namespaced_point(index: int) -> str:
    code = f"P-NS-{index:05d}"
    return (
        f'    <d:point code="{code}" kind="depot">'
        f"<d:name>Delivery point {code}</d:name>"
        f"<d:code>{code}</d:code>"
        f"<d:region>Region {index % 9}</d:region>"
        f"<d:note>Handover open &amp; verified #{index}</d:note>"
        f"</d:point>"
    )


def _build_delivery_catalogs() -> dict[str, Selector]:
    points_a = "\n".join(
        _plain_point(index, "P-A") for index in range(1, CAT_A_COUNT + 1)
    )
    points_b = "\n".join(
        _plain_point(index, "P-B") for index in range(1, CAT_B_COUNT + 1)
    )
    points_ns = "\n".join(
        _namespaced_point(index) for index in range(1, CAT_NS_COUNT + 1)
    )

    xml_root_a = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<delivery catalog-source="fixed-local-example">\n'
        '  <catalog id="CAT-A" region="north">\n'
        f"{points_a}\n"
        "  </catalog>\n"
        '  <catalog id="CAT-B" region="south">\n'
        f"{points_b}\n"
        "  </catalog>\n"
        '  <catalog id="CAT-SHARED" region="cross-root">\n'
        f"    {DUP_MARKUP}\n"
        "  </catalog>\n"
        "</delivery>\n"
    )
    xml_root_b = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<d:delivery xmlns:d="urn:gsb:delivery" '
        'catalog-source="fixed-local-example">\n'
        '  <d:catalog id="CAT-NS" region="east">\n'
        f"{points_ns}\n"
        "  </d:catalog>\n"
        "</d:delivery>\n"
    )
    xml_root_c = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<delivery catalog-source="fixed-local-example">'
        f'<catalog id="CAT-COPY" region="west">{DUP_MARKUP}</catalog>'
        "</delivery>\n"
    )

    return {
        "root_a": Selector(text=xml_root_a, type="xml"),
        "root_b": Selector(text=xml_root_b, type="xml"),
        "root_c": Selector(text=xml_root_c, type="xml"),
    }


def _native_rule_values(targets: list[Selector], rule: BatchRule) -> list[str]:
    return [
        value
        for selector in targets
        for value in selector.re(rule.pattern, replace_entities=rule.replace_entities)
    ]


def run_fixed_catalog_check(verbose: bool = False) -> dict[str, Any]:
    """Run the full fixed example; assert every invariant and return metrics."""
    roots = _build_delivery_catalogs()
    root_a = roots["root_a"]
    root_b = roots["root_b"]
    root_c = roots["root_c"]

    points_a = root_a.xpath("//catalog[@id='CAT-A']/point")
    points_b = root_a.xpath("//catalog[@id='CAT-B']/point")
    dup_a = root_a.xpath("//catalog[@id='CAT-SHARED']/point")[0]
    points_ns = root_b.xpath("//d:catalog[@id='CAT-NS']/d:point", namespaces=NAMESPACES)
    dup_c = root_c.xpath("//catalog[@id='CAT-COPY']/point")[0]

    main_targets: list[Selector] = (
        list(points_a) + list(points_b) + [dup_a] + list(points_ns) + [dup_c]
    )
    main_labels: list[str] = [
        *[f"root-A/CAT-A/p{index + 1:05d}" for index in range(CAT_A_COUNT)],
        *[f"root-A/CAT-B/p{index + 1:05d}" for index in range(CAT_B_COUNT)],
        "root-A/CAT-SHARED/DUP-001",
        *[f"root-B/CAT-NS/p{index + 1:05d}" for index in range(CAT_NS_COUNT)],
        "root-C/CAT-COPY/DUP-001",
    ]
    target_count = len(main_targets)
    assert target_count == CAT_A_COUNT + CAT_B_COUNT + 1 + CAT_NS_COUNT + 1

    checks: dict[str, bool] = {}

    # --- Different read orders must yield the same ordered results --------
    reversed_targets = list(reversed(main_targets))
    interleaved: list[Selector] = []
    groups = [list(points_a), list(points_b), list(points_ns), [dup_a], [dup_c]]
    for position in range(max(len(group) for group in groups)):
        interleaved.extend(group[position] for group in groups if position < len(group))

    orderings = {
        "document": main_targets,
        "reversed": reversed_targets,
        "interleaved": interleaved,
    }
    for order_name, ordered in orderings.items():
        reader = BatchReader(ordered)
        for rule in CATALOG_RULES:
            batch_values = reader.re(rule.pattern)
            native_values = _native_rule_values(ordered, rule)
            assert batch_values == native_values, (order_name, rule.name)
        reversed_rule_reader = BatchReader(ordered)
        for rule in reversed(CATALOG_RULES):
            assert reversed_rule_reader.re(rule.pattern) == _native_rule_values(
                ordered, rule
            )
    checks["read_orders_match_native"] = True

    # --- Entity rule switch on the same cached node -----------------------
    entity_selector = Selector(text=ENTITY_HTML_BODY)
    entity_script = entity_selector.xpath("//script")
    entity_pattern = re.compile(r'{"foo":(.*)}')
    entity_reader = BatchReader(entity_script)
    entity_on = entity_reader.re(entity_pattern, replace_entities=True)
    entity_off = entity_reader.re(entity_pattern, replace_entities=False)
    assert entity_on == entity_script.re(entity_pattern, replace_entities=True)
    assert entity_off == entity_script.re(entity_pattern, replace_entities=False)
    assert entity_on != entity_off
    checks["entity_rule_switch"] = True

    # --- Cross-root identical text keeps separate evidence ----------------
    cross_reader = BatchReader(
        [dup_a, dup_c], labels=["root-A/CAT-SHARED", "root-C/CAT-COPY"]
    )
    with count_native_tostring() as cross_first:
        cross_records = cross_reader.matches(CODE_CHILD)
    assert cross_first["calls"] == 2
    assert [record.node for record in cross_records] == [dup_a.root, dup_c.root]
    assert cross_records[0].source == "root-A/CAT-SHARED"
    assert cross_records[1].source == "root-C/CAT-COPY"
    with count_native_tostring() as cross_reread:
        cross_reader.matches(CODE_CHILD)
    assert cross_reread["calls"] == 0
    checks["cross_root_same_text"] = True

    # --- Naive status quo: every rule re-serializes every node, twice -----
    with count_native_tostring() as naive_window:
        for _round in range(2):
            for selector in main_targets:
                for rule in CATALOG_RULES:
                    selector.re(rule.pattern, replace_entities=rule.replace_entities)
    native_two_round_calls = naive_window["calls"]
    assert native_two_round_calls == 2 * target_count * len(CATALOG_RULES)

    # --- Batch round 1: one serialization per distinct node ----------------
    metric_reader = BatchReader(main_targets, labels=main_labels)
    with count_native_tostring() as batch_r1:
        first_report = metric_reader.read_rules(CATALOG_RULES)
    batch_round1_calls = batch_r1["calls"]
    assert batch_round1_calls == target_count
    assert metric_reader.stats().native_serializations == target_count

    # --- Batch round 2: no correction, everything reused --------------------
    with count_native_tostring() as batch_r2:
        metric_reader.read_rules(CATALOG_RULES)
    batch_round2_stable_calls = batch_r2["calls"]
    assert batch_round2_stable_calls == 0

    # --- Required mutation 1: drop a lower point, read parent via alias ---
    catalog_a = root_a.xpath("//catalog[@id='CAT-A']")[0]
    catalog_a_alias = root_a.xpath("/delivery/catalog[1]")[0]
    assert catalog_a.root is catalog_a_alias.root
    parent_reader = BatchReader(
        [catalog_a, catalog_a_alias], labels=["CAT-A-primary", "CAT-A-alias"]
    )
    sibling_reader = BatchReader(list(points_a))
    sibling_before = sibling_reader.re(SEQUENCE)

    with count_native_tostring() as parent_before_window:
        parent_before = parent_reader.re(SEQUENCE)
    assert parent_before_window["calls"] == 1
    expected_a_sequence = [f"P-A-{index:05d}" for index in range(1, CAT_A_COUNT + 1)]
    assert parent_before == expected_a_sequence + expected_a_sequence

    victim = points_a[7]
    assert victim.re(SEQUENCE) == ["P-A-00008"]
    victim.drop()

    with count_native_tostring() as parent_after_window:
        parent_after = parent_reader.re(SEQUENCE)
    assert parent_after_window["calls"] == 1
    surviving_a = [code for code in expected_a_sequence if code != "P-A-00008"]
    assert parent_after == surviving_a + surviving_a
    assert "P-A-00008" not in parent_after
    assert parent_reader.stats().native_serializations == 2

    with count_native_tostring() as parent_stable_window:
        parent_reader.re(SEQUENCE)
    assert parent_stable_window["calls"] == 0

    with count_native_tostring() as sibling_window:
        sibling_after = sibling_reader.re(SEQUENCE)
    assert sibling_window["calls"] == 0
    assert sibling_after == sibling_before

    checks["delete_then_alias_parent"] = True

    # --- Required mutation 2: strip prefixes of the namespaced subtree ------
    catalog_ns = root_b.xpath("//d:catalog[@id='CAT-NS']", namespaces=NAMESPACES)[0]
    catalog_ns.remove_namespaces()

    # A content correction in one CAT-B point (general mutation coverage).
    edited_point = points_b[3]
    edited_code_child = edited_point.xpath("./code")[0]
    edited_code_child.root.text = "P-B-00004-R"
    edited_point.root.set("code", "P-B-00004-R")

    # --- Batch correction round: only affected nodes re-serialize ---------
    with count_native_tostring() as batch_r3:
        corrected_report = metric_reader.read_rules(CATALOG_RULES)
    batch_correction_calls = batch_r3["calls"]
    # 500 namespaced points lost their prefixes; the edited CAT-B point
    # changed; the dropped CAT-A point's own serialization is unchanged and
    # all other catalogs/nodes are untouched.
    assert batch_correction_calls == CAT_NS_COUNT + 1

    for rule in CATALOG_RULES:
        assert corrected_report.values[rule.name] == _native_rule_values(
            main_targets, rule
        )
    assert "P-B-00004-R" in corrected_report.values["code_attr"]

    with count_native_tostring() as batch_r4:
        metric_reader.read_rules(CATALOG_RULES)
    assert batch_r4["calls"] == 0
    checks["correction_scoped_invalidation"] = True

    batch_total_calls = (
        batch_round1_calls + batch_round2_stable_calls + batch_correction_calls
    )
    reduction_percent = (
        100.0 * (native_two_round_calls - batch_total_calls) / native_two_round_calls
    )
    assert reduction_percent > 70.0

    report = {
        "catalog_sizes": {
            "root_A_CAT_A": CAT_A_COUNT,
            "root_A_CAT_B": CAT_B_COUNT,
            "root_B_CAT_NS": CAT_NS_COUNT,
            "cross_root_dup": 2,
        },
        "targets": target_count,
        "rules_per_target": len(CATALOG_RULES),
        "native_two_round_calls": native_two_round_calls,
        "batch_round1_calls": batch_round1_calls,
        "batch_round2_stable_calls": batch_round2_stable_calls,
        "batch_correction_round_calls": batch_correction_calls,
        "batch_stable_followup_calls": batch_r4["calls"],
        "batch_total_calls": batch_total_calls,
        "reduction_percent": round(reduction_percent, 2),
        "parent_alias_before_calls": parent_before_window["calls"],
        "parent_alias_after_calls": parent_after_window["calls"],
        "parent_alias_stable_calls": parent_stable_window["calls"],
        "sibling_reread_calls_after_drop": sibling_window["calls"],
        "cross_root_first_calls": cross_first["calls"],
        "cross_root_reread_calls": cross_reread["calls"],
        "entity_on": entity_on,
        "entity_off": entity_off,
        "checks": checks,
        "first_report_code_count": len(first_report["code_attr"]),
        "corrected_code_attr_has_edit": "P-B-00004-R" in corrected_report["code_attr"],
    }

    if verbose:
        _print_report(report, parent_after, cross_records)
    return report


def _print_report(
    report: dict[str, Any],
    parent_after: list[str],
    cross_records: list[BatchMatch],
) -> None:
    line = "=" * 72
    print(line)
    print("Parsel batch extraction - fixed delivery catalog verification")
    print(line)
    sizes = report["catalog_sizes"]
    print(
        "Catalog sizes: "
        f"CAT-A={sizes['root_A_CAT_A']}, CAT-B={sizes['root_A_CAT_B']}, "
        f"CAT-NS={sizes['root_B_CAT_NS']}, cross-root DUP pair=2"
    )
    print(
        f"Batch targets={report['targets']}, "
        f"regex rules per target={report['rules_per_target']}"
    )
    print("-" * 72)
    print("Native serialization (lxml.etree.tostring) call counts:")
    print(
        f"  naive per-rule x 2 verification rounds : "
        f"{report['native_two_round_calls']:>6}"
    )
    print(
        f"  batch round 1 (one serialization/node)  : {report['batch_round1_calls']:>6}"
    )
    print(
        f"  batch round 2 (stable, reused cache)    : "
        f"{report['batch_round2_stable_calls']:>6}"
    )
    print(
        f"  batch correction round (affected only) : "
        f"{report['batch_correction_round_calls']:>6}"
    )
    print(
        f"  batch stable follow-up                  : "
        f"{report['batch_stable_followup_calls']:>6}"
    )
    print(
        f"  batch total vs naive total              : "
        f"{report['batch_total_calls']:>6} / "
        f"{report['native_two_round_calls']} "
        f"(-{report['reduction_percent']:.1f}%)"
    )
    print("-" * 72)
    print("Scenario counts:")
    print(
        "  delete P-A-00008 then parent via alias: "
        f"before calls={report['parent_alias_before_calls']}, "
        f"after calls={report['parent_alias_after_calls']}, "
        f"stable calls={report['parent_alias_stable_calls']}; "
        f"parent sequence entries after delete={len(parent_after)}"
    )
    print(
        "  sibling point re-read after drop calls  : "
        f"{report['sibling_reread_calls_after_drop']} (stable nodes reused)"
    )
    print(
        "  cross-root identical text               : "
        f"first calls={report['cross_root_first_calls']} "
        f"(two distinct nodes), reread calls="
        f"{report['cross_root_reread_calls']}"
    )
    for record in cross_records:
        print(
            f"    evidence: source={record.source!r} value={record.value!r} "
            f"node_id={id(record.node):#x}"
        )
    print(
        "  entity rule switch                      : "
        f"replace_entities=True -> {report['entity_on']!r}"
    )
    print(f"    replace_entities=False -> {report['entity_off']!r}")
    print(
        "  corrected CAT-B code attribute updated : "
        f"{report['corrected_code_attr_has_edit']}"
    )
    print("-" * 72)
    print("Checks passed:")
    for name, passed in report["checks"].items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    print(line)


def test_fixed_delivery_catalog_example() -> None:
    report = run_fixed_catalog_check(verbose=False)
    assert report["checks"] == {
        "read_orders_match_native": True,
        "entity_rule_switch": True,
        "cross_root_same_text": True,
        "delete_then_alias_parent": True,
        "correction_scoped_invalidation": True,
    }
    assert report["native_two_round_calls"] == 16812
    assert report["batch_round1_calls"] == 2802
    assert report["batch_round2_stable_calls"] == 0
    assert report["batch_correction_round_calls"] == 501
    assert report["reduction_percent"] > 70.0


def main() -> int:
    report = run_fixed_catalog_check(verbose=True)
    return 0 if all(report["checks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
