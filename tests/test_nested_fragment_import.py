"""Regression suite for nested-fragment import built on Parsel.

The catalog parsing group reuses Parsel's outer parse and imports nested
chunks as independent Selectors.  These tests pin the interaction of three
stateful concerns that only surface together:

* shared document state -- two Selectors may wrap the same lxml child node,
  so ``drop()`` / ``remove_namespaces()`` on one route changes what the other
  route sees;
* encoding -- one caller supplies XML raw bytes plus an encoding while another
  supplies already-decoded Python text; the outer encoding declaration and an
  embedded fragment declaration may disagree, and rebuilt fragments must be
  parsed from their actual Unicode characters;
* query root -- absolute XPath on a nested selector starts at the document
  root (and warns), while relative XPath starts at the wrapped node; ad-hoc
  namespace prefix overrides live for one call only.

The paired fixture generator lives in ``nested_catalog_fixtures`` and the
reference pipeline plus three faulty paired implementations in
``nested_catalog_workflow``.  Expectations are anchored to the generated
specs, captured lxml objects and node positions (tree paths / sibling
indices / object identity), never reverse-computed from tested
``getall()`` strings.
"""

from __future__ import annotations

import json
import warnings
from typing import TYPE_CHECKING

import pytest
from lxml import etree
from lxml import html as lxml_html
from nested_catalog_fixtures import (
    CATALOG_NS_V1,
    CATALOG_NS_V2,
    LABEL,
    PRODUCTS,
    RESTOCK_NS,
    CatalogScenario,
    build_scenario,
    encoding_pair,
    generator_main,
    namespace_pair,
    regression_matrix,
    write_fixture_bundle,
)
from nested_catalog_workflow import (
    ImportedCatalog,
    assert_catalog_oracle,
    check_catalog_oracle,
    import_batch_with_stale_cross_tree_fill,
    import_catalog,
    import_grafted_mutant,
    import_reenveloped_mutant,
)

from parsel import AbsoluteXPathWarning, Selector, SelectorList

if TYPE_CHECKING:
    from pathlib import Path

MATRIX_SCENARIOS = regression_matrix()
MATRIX_IDS = [scenario.scenario_id for scenario in MATRIX_SCENARIOS]


def _flat_extract(bundle: ImportedCatalog) -> dict[str, dict[str, list[str]]]:
    """Flat string view used to show two implementations can agree on strings."""

    return {
        sku: {
            "titles": fragment.xml_selector.xpath(".//r:title/text()").getall(),
            "item_codes": fragment.xml_selector.xpath(
                "./r:slots/r:slot/r:item/@code"
            ).getall(),
            "item_texts": fragment.xml_selector.xpath(
                "./r:slots/r:slot/r:item/text()"
            ).getall(),
            "rich_texts": fragment.rich_html_selector.xpath("//text()").getall(),
            "attr_texts": fragment.attr_html_selector.xpath("//text()").getall(),
        }
        for sku, fragment in bundle.fragments.items()
    }


class TestPairedFixtureGenerator:
    """The generator emits reproducible paired changes along the three axes."""

    def test_encoding_pair_round_trips_and_only_outer_label_differs(self) -> None:
        utf8_scenario, gb_scenario = encoding_pair()

        assert utf8_scenario.encoding == "utf-8"
        assert gb_scenario.encoding == "gb18030"
        assert utf8_scenario.encoding_label == "UTF-8"
        assert gb_scenario.encoding_label == "GB18030"
        assert utf8_scenario.outer_bytes.decode("utf-8") == utf8_scenario.outer_text
        assert gb_scenario.outer_bytes.decode("gb18030") == gb_scenario.outer_text

        # Normalizing the outer declaration label makes the two envelopes
        # character-identical: the encoding axis changes delivery bytes only.
        normalized_utf8 = utf8_scenario.outer_text.replace(
            'encoding="UTF-8"', 'encoding="GB18030"', 1
        )
        assert normalized_utf8 == gb_scenario.outer_text

        # The embedded fragment declaration stays UTF-8 even when the outer
        # envelope is advertised as GB18030: the two declarations differ.
        assert 'encoding="UTF-8"' in gb_scenario.products[0].chunk_src
        assert gb_scenario.encoding_label != "UTF-8"

        # The envelope really carries doubly XML-escaped HTML markers.
        marker = b"&amp;lt;strong&amp;gt;"
        assert marker in utf8_scenario.outer_bytes
        assert marker in gb_scenario.outer_bytes

    def test_namespace_pair_changes_only_the_uri(self) -> None:
        v1, v2 = namespace_pair()

        assert v1.ns_uri == CATALOG_NS_V1
        assert v2.ns_uri == CATALOG_NS_V2
        assert v1.outer_text.replace(CATALOG_NS_V1, CATALOG_NS_V2) == v2.outer_text
        assert [product.sku for product in v1.products] == [
            product.sku for product in v2.products
        ]
        assert v1.products[0].chunk_src == v2.products[0].chunk_src
        assert v1.products[1].chunk_src == v2.products[1].chunk_src

    def test_two_restock_fragments_share_label_but_differ_in_nodes(self) -> None:
        first, second = PRODUCTS

        assert first.label == second.label == LABEL == "补货"
        assert first.sku == "P-1001"
        assert second.sku == "P-1002"
        assert first.position == 1
        assert second.position == 2

        # Both visible fragments are exactly one 补货 heading.
        assert first.chunk_src.count(f"<r:title>{LABEL}</r:title>") == 1
        assert second.chunk_src.count(f"<r:title>{LABEL}</r:title>") == 1

        # First product: a genuinely present but empty sub-item node.
        assert first.has_empty_subitem is True
        assert first.empty_item_code == "ITM-EMPTY-A1"
        assert '<r:item code="ITM-EMPTY-A1"></r:item>' in first.chunk_src

        # Second product: the corresponding node does not exist at all.
        assert second.has_empty_subitem is False
        assert second.empty_item_code is None
        assert "<r:item" not in second.chunk_src
        assert "<r:slot>" not in second.chunk_src
        assert "<r:slot " not in second.chunk_src
        assert "<r:slots/>" in second.chunk_src

        # Escaped HTML is present both in fragment text and in an attribute.
        assert "&lt;strong&gt;补货提醒&lt;/strong&gt;" in first.chunk_src
        assert 'data-html="&lt;em&gt;属性中的HTML甲&lt;/em&gt;"' in first.chunk_src
        assert 'data-html="&lt;em&gt;属性中的HTML乙&lt;/em&gt;"' in second.chunk_src

    def test_generator_cli_writes_reproducible_bundle(self, tmp_path: Path) -> None:
        first_out = tmp_path / "bundle-one"
        return_code = generator_main(["--out", str(first_out)])
        assert return_code == 0

        manifest = json.loads((first_out / "manifest.json").read_text("utf-8"))
        artifact_names = set(manifest["artifacts"])
        assert {
            "catalog__utf-8__ns-v1.xml",
            "catalog__gb18030__ns-v1.xml",
            "catalog__utf-8__ns-v2.xml",
            "chunk__P-1001.xml",
            "chunk__P-1002.xml",
            "manifest.json",
        } <= artifact_names | {"manifest.json"}

        second_out = tmp_path / "bundle-two"
        write_fixture_bundle(second_out)
        for name in artifact_names:
            assert (first_out / name).read_bytes() == (second_out / name).read_bytes()

        # The emitted GB18030 artifact is real GB18030 bytes and Parsel reads
        # the Chinese labels through the bytes + encoding entry point.
        gb_bytes = (first_out / "catalog__gb18030__ns-v1.xml").read_bytes()
        generated = Selector(
            body=gb_bytes,
            encoding="gb18030",
            type="xml",
            namespaces={"cat": CATALOG_NS_V1},
        )
        assert generated.xpath("//cat:title/text()").getall() == [LABEL, LABEL]


class TestReferencePipelineOracle:
    """The correct pipeline passes the object/position oracle on every axis."""

    @pytest.mark.parametrize("scenario", MATRIX_SCENARIOS, ids=MATRIX_IDS)
    @pytest.mark.parametrize("ingestion", ["bytes", "text"])
    def test_reference_pipeline_satisfies_oracle(
        self, scenario: CatalogScenario, ingestion: str
    ) -> None:
        bundle = import_catalog(scenario, ingestion=ingestion)
        assert_catalog_oracle(scenario, bundle)

    def test_bytes_and_decoded_text_entries_agree_on_generator_truth(self) -> None:
        scenario = build_scenario("entry-equivalence-gb", encoding="gb18030")
        from_bytes = import_catalog(scenario, ingestion="bytes")
        from_text = import_catalog(scenario, ingestion="text")

        for sku in ("P-1001", "P-1002"):
            spec = scenario.product(sku)
            assert from_bytes.fragments[sku].source == spec.chunk_src
            assert from_text.fragments[sku].source == spec.chunk_src
            assert (
                from_bytes.outer.xpath("//cat:title/text()").getall()
                == from_text.outer.xpath("//cat:title/text()").getall()
                == [LABEL, LABEL]
            )


class TestSharedNodesAndRebuiltTrees:
    """Two shared Selectors, one independent character-built selector and HTML."""

    def test_two_shared_selectors_wrap_the_same_lxml_child(self) -> None:
        scenario = build_scenario("shared-node-identity")
        bundle = import_catalog(scenario)
        pair = bundle.shared_products["P-1001"]
        node = bundle.product_nodes["P-1001"]

        assert pair.node is node
        assert pair.first is not pair.second
        assert pair.first.root is node
        assert pair.second.root is node
        assert type(pair.first) is Selector
        assert type(pair.second) is Selector
        assert isinstance(node, etree._Element)
        assert node.tag == f"{{{CATALOG_NS_V1}}}product"
        assert node.get("sku") == "P-1001"
        assert node.getparent() is bundle.outer.root

        tree = bundle.outer.root.getroottree()
        assert tree.getpath(node) == "/cat:catalog/cat:product[1]"
        assert list(node.getparent()).index(node) == 0

        # The captured outer list still holds the original node objects.
        assert bundle.product_list[0].root is node
        assert bundle.product_list[1].root is bundle.product_nodes["P-1002"]
        assert bundle.shared_root.first.root is bundle.outer.root
        assert bundle.shared_root.second.root is bundle.outer.root

    def test_independent_fragment_selector_owns_a_separate_root(self) -> None:
        scenario = build_scenario("independent-root")
        bundle = import_catalog(scenario)
        fragment = bundle.fragments["P-1001"]
        root = fragment.xml_selector.root

        assert fragment.xml_selector.type == "xml"
        assert isinstance(root, etree._Element)
        assert root.tag == f"{{{RESTOCK_NS}}}restock"
        assert root.getparent() is None
        with pytest.raises(ValueError, match="not in this tree"):
            bundle.outer.root.getroottree().getpath(root)
        assert root is not bundle.chunk_nodes["P-1001"]

        # It is rebuilt from exactly the Unicode characters captured from the
        # outer parse, not from the outer bytes or an envelope re-interpretation.
        assert fragment.source == scenario.product("P-1001").chunk_src
        assert bundle.chunk_nodes["P-1001"].text == fragment.source

    def test_html_trees_are_real_html_roots_parsing_actual_characters(self) -> None:
        scenario = build_scenario("html-tree-roots")
        bundle = import_catalog(scenario)

        for sku in ("P-1001", "P-1002"):
            fragment = bundle.fragments[sku]
            spec = scenario.product(sku)

            for html_selector, expected_texts in (
                (fragment.rich_html_selector, list(spec.rich_texts)),
                (fragment.attr_html_selector, [spec.attr_text]),
                (fragment.outer_note_html_selector, [spec.outer_note_text]),
            ):
                assert html_selector.type == "html"
                assert isinstance(html_selector.root, lxml_html.HtmlElement)
                assert html_selector.root.tag == "html"
                assert html_selector.xpath("//text()").getall() == expected_texts

            assert fragment.rich_html_selector.css("strong::text").getall() == [
                spec.rich_texts[0]
            ]
            assert fragment.rich_html_selector.css("span.tag::text").getall() == [
                spec.rich_texts[1]
            ]
            assert fragment.attr_html_selector.css("em::text").getall() == [
                spec.attr_text
            ]
            assert fragment.outer_note_html_selector.css("b::text").getall() == [
                spec.outer_note_text
            ]

            # The HTML trees are distinct from each other and from the XML tree.
            assert (
                fragment.rich_html_selector.root is not fragment.attr_html_selector.root
            )
            assert fragment.rich_html_selector.root is not fragment.xml_selector.root

        # One unescape happened during the outer XML parse (chunk text still
        # contains XML entity references); the fragment XML parse performs the
        # second unescape so the HTML tree sees real tags.
        first = bundle.fragments["P-1001"]
        assert "&lt;strong&gt;" in first.source
        assert "<strong>" in first.rich_html_selector.get()


class TestEmptySubitemVersusMissingNode:
    """The two 补货 fragments must not be collapsed by their shared label."""

    def test_first_fragment_has_an_empty_but_present_subitem(self) -> None:
        bundle = import_catalog(build_scenario("empty-subitem"))
        fragment = bundle.fragments["P-1001"]

        assert len(fragment.item_list) == 1
        item_selector = fragment.item_list[0]
        item_node = item_selector.root
        assert isinstance(item_node, etree._Element)
        assert item_node.tag == f"{{{RESTOCK_NS}}}item"
        assert item_node.get("code") == "ITM-EMPTY-A1"
        assert item_node.text is None
        assert item_selector.xpath("./text()").getall() == []
        assert (
            fragment.xml_selector.xpath("./r:slots/r:slot/r:item/text()").getall() == []
        )

        slot_node = item_node.getparent()
        assert slot_node is not None
        assert slot_node.tag == f"{{{RESTOCK_NS}}}slot"
        assert list(slot_node).index(item_node) == 0
        assert fragment.xml_selector.root.getroottree().getpath(item_node) == (
            "/r:restock/r:slots/r:slot/r:item"
        )

        # Serialized value is the present empty element, never None.
        assert item_selector.get() == (
            f'<r:item xmlns:r="{RESTOCK_NS}" code="ITM-EMPTY-A1"/>'
        )
        assert fragment.item_list.get() == item_selector.get()
        assert fragment.item_list.get(default="MISSING") == item_selector.get()
        assert bool(item_selector) is True

        title = fragment.xml_selector.xpath("./r:title")[0]
        assert title.get() == f'<r:title xmlns:r="{RESTOCK_NS}">补货</r:title>'

    def test_second_fragment_has_no_corresponding_node(self) -> None:
        bundle = import_catalog(build_scenario("missing-subitem"))
        fragment = bundle.fragments["P-1002"]

        assert len(fragment.item_list) == 0
        assert fragment.item_list.get() is None
        assert fragment.item_list.get(default="ABSENT") == "ABSENT"
        assert fragment.item_nodes == []

        slots = fragment.xml_selector.xpath("./r:slots")
        assert len(slots) == 1
        assert len(slots[0].root) == 0
        assert fragment.xml_selector.xpath("./r:slots/r:slot").getall() == []
        assert fragment.xml_selector.xpath("./r:slots/r:slot/r:item").getall() == []
        assert (
            fragment.xml_selector.xpath("./r:slots/r:slot/r:item/text()").getall() == []
        )

        # The visually identical heading and the HTML payload are still real.
        assert fragment.xml_selector.xpath("./r:title/text()").getall() == [LABEL]
        assert fragment.rich_html_selector.css("span.tag::text").getall() == ["常规"]
        assert fragment.attr_html_selector.css("em::text").getall() == [
            "属性中的HTML乙"
        ]

    def test_identical_labels_anchor_to_different_objects_and_positions(self) -> None:
        bundle = import_catalog(build_scenario("same-label-different-products"))

        title_a = bundle.fragments["P-1001"].xml_selector.xpath("./r:title")[0]
        title_b = bundle.fragments["P-1002"].xml_selector.xpath("./r:title")[0]
        assert title_a.root is not title_b.root
        assert title_a.root.text == title_b.root.text == LABEL

        outer_titles = bundle.outer.xpath("//cat:title")
        paths = [
            bundle.outer.root.getroottree().getpath(sel.root) for sel in outer_titles
        ]
        assert paths == [
            "/cat:catalog/cat:product[1]/cat:title",
            "/cat:catalog/cat:product[2]/cat:title",
        ]
        assert outer_titles[0].root.getparent() is bundle.product_nodes["P-1001"]
        assert outer_titles[1].root.getparent() is bundle.product_nodes["P-1002"]


class TestXPathRootAndAbsoluteWarning:
    """Absolute and relative XPath have different actual starting points."""

    def test_relative_xpath_starts_at_the_nested_shared_node(self) -> None:
        bundle = import_catalog(build_scenario("xpath-relative-root"))
        pair = bundle.shared_products["P-1001"]

        relative_titles = pair.first.xpath("./cat:title")
        assert len(relative_titles) == 1
        title_node = relative_titles[0].root
        assert bundle.outer.root.getroottree().getpath(title_node) == (
            "/cat:catalog/cat:product[1]/cat:title"
        )
        assert title_node.text == LABEL
        assert pair.first.xpath("./cat:chunk/@sku").getall() == ["P-1001"]

    def test_absolute_xpath_on_nested_selector_starts_at_document_root_and_warns(
        self,
    ) -> None:
        bundle = import_catalog(build_scenario("xpath-absolute-root"))
        pair = bundle.shared_products["P-1001"]

        with pytest.warns(
            AbsoluteXPathWarning,
            match=r"Absolute XPath '//cat:title' used on a nested selector",
        ) as record:
            absolute_titles = pair.first.xpath("//cat:title")

        assert len(record) == 1
        assert record[0].category is AbsoluteXPathWarning
        # Flat label strings are identical for the two 补货 headings; the
        # original node objects and tree positions keep the products apart.
        assert [selector.root.text for selector in absolute_titles] == [LABEL, LABEL]
        assert absolute_titles.getall() == [
            f'<cat:title xmlns:cat="{CATALOG_NS_V1}">补货</cat:title>',
            f'<cat:title xmlns:cat="{CATALOG_NS_V1}">补货</cat:title>',
        ]
        paths = [
            bundle.outer.root.getroottree().getpath(sel.root) for sel in absolute_titles
        ]
        assert paths == [
            "/cat:catalog/cat:product[1]/cat:title",
            "/cat:catalog/cat:product[2]/cat:title",
        ]
        assert absolute_titles[0].root.getparent() is bundle.product_nodes["P-1001"]
        assert absolute_titles[1].root.getparent() is bundle.product_nodes["P-1002"]

    def test_absolute_xpath_on_independent_root_does_not_warn(self) -> None:
        bundle = import_catalog(build_scenario("xpath-independent-root"))
        fragment = bundle.fragments["P-1001"].xml_selector

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fragment_result = fragment.xpath("//r:title")
            outer_result = bundle.outer.xpath("//cat:title")

        assert not [w for w in caught if issubclass(w.category, AbsoluteXPathWarning)]
        assert fragment_result.getall() == [
            f'<r:title xmlns:r="{RESTOCK_NS}">补货</r:title>'
        ]
        assert [selector.root.text for selector in outer_result] == [LABEL, LABEL]

    def test_absolute_warning_via_selectorlist_points_at_the_test(self) -> None:
        bundle = import_catalog(build_scenario("xpath-list-warning"))
        nested_list = SelectorList([bundle.shared_products["P-1001"].first])

        with pytest.warns(AbsoluteXPathWarning) as record:
            nested_list.xpath("//cat:title")

        assert record[0].filename == __file__

    def test_absolute_and_relative_chunk_scopes_differ(self) -> None:
        bundle = import_catalog(build_scenario("xpath-chunk-scope"))
        pair = bundle.shared_products["P-1001"]

        with pytest.warns(AbsoluteXPathWarning):
            absolute_chunks = pair.first.xpath("//cat:chunk")
        relative_chunks = pair.first.xpath("./cat:chunk")

        assert len(absolute_chunks) == 2
        assert len(relative_chunks) == 1
        chunk_tree = bundle.outer.root.getroottree()
        assert chunk_tree.getpath(absolute_chunks[0].root) == (
            "/cat:catalog/cat:product[1]/cat:chunk"
        )
        assert chunk_tree.getpath(absolute_chunks[1].root) == (
            "/cat:catalog/cat:product[2]/cat:chunk"
        )
        assert chunk_tree.getpath(relative_chunks[0].root) == (
            "/cat:catalog/cat:product[1]/cat:chunk"
        )


class TestNamespaceOverrideScope:
    """A per-call prefix override must not rebind the selector."""

    def test_adhoc_override_of_existing_prefix_is_single_call_only(self) -> None:
        scenario = build_scenario("ns-override--existing", ns_uri=CATALOG_NS_V1)
        bundle = import_catalog(scenario)
        outer = bundle.outer

        assert outer.namespaces["cat"] == CATALOG_NS_V1
        assert outer.xpath("//cat:title/text()").getall() == [LABEL, LABEL]

        assert (
            outer.xpath(
                "//cat:title/text()", namespaces={"cat": "urn:override-empty"}
            ).getall()
            == []
        )
        assert outer.namespaces["cat"] == CATALOG_NS_V1
        assert outer.xpath("//cat:title/text()").getall() == [LABEL, LABEL]

    def test_temporary_new_prefix_is_not_stored_or_inherited(self) -> None:
        bundle = import_catalog(build_scenario("ns-override-new-prefix"))
        fragment = bundle.fragments["P-1001"].xml_selector

        assert "zz" not in fragment.namespaces
        temp_result = fragment.xpath("//zz:title/text()", namespaces={"zz": RESTOCK_NS})
        assert temp_result.getall() == [LABEL]
        assert "zz" not in fragment.namespaces

        child = fragment.xpath("./r:title")[0]
        assert "zz" not in child.namespaces
        assert child.namespaces["r"] == RESTOCK_NS

        # Overriding the persisted r prefix for one call also stays local.
        assert (
            fragment.xpath("./r:title/text()", namespaces={"r": "urn:wrong"}).getall()
            == []
        )
        assert fragment.namespaces["r"] == RESTOCK_NS
        assert fragment.xpath("./r:title/text()").getall() == [LABEL]

    def test_paired_namespace_uris_do_not_rebind_each_other(self) -> None:
        v1 = build_scenario("ns-pair-v1", ns_uri=CATALOG_NS_V1)
        v2 = build_scenario("ns-pair-v2", ns_uri=CATALOG_NS_V2)
        bundle_v1 = import_catalog(v1)
        bundle_v2 = import_catalog(v2)

        assert bundle_v1.outer.xpath("//cat:title/text()").getall() == [LABEL, LABEL]
        assert bundle_v2.outer.xpath("//cat:title/text()").getall() == [LABEL, LABEL]

        assert (
            bundle_v1.outer.xpath(
                "//cat:title/text()", namespaces={"cat": CATALOG_NS_V2}
            ).getall()
            == []
        )
        assert bundle_v1.outer.namespaces["cat"] == CATALOG_NS_V1
        assert (
            bundle_v2.outer.xpath(
                "//cat:title/text()", namespaces={"cat": CATALOG_NS_V1}
            ).getall()
            == []
        )
        assert bundle_v2.outer.namespaces["cat"] == CATALOG_NS_V2
        assert (
            bundle_v1.shared_products["P-1001"].first.namespaces["cat"] == CATALOG_NS_V1
        )


class TestSharedStateMutation:
    """Mutations through one shared route reshape what the other route sees."""

    @staticmethod
    def _assert_independent_fragments_still_queryable(bundle: ImportedCatalog) -> None:
        first = bundle.fragments["P-1001"]
        second = bundle.fragments["P-1002"]

        assert len(first.item_list) == 1
        assert first.item_list[0].root.get("code") == "ITM-EMPTY-A1"
        assert len(second.item_list) == 0
        assert first.rich_html_selector.css("span.tag::text").getall() == ["加急"]
        assert second.rich_html_selector.css("span.tag::text").getall() == ["常规"]
        assert first.attr_html_selector.css("em::text").getall() == ["属性中的HTML甲"]
        assert second.attr_html_selector.css("em::text").getall() == ["属性中的HTML乙"]

        # A fresh selector rebuilt from the captured source characters survives
        # every mutation performed on the original outer tree.
        rebuilt = Selector(text=first.source, type="xml", namespaces={"r": RESTOCK_NS})
        assert rebuilt.xpath("./r:slots/r:slot/r:item/@code").getall() == [
            "ITM-EMPTY-A1"
        ]

    def test_drop_through_one_shared_route_is_visible_to_the_other(self) -> None:
        scenario = build_scenario("shared-drop-visibility")
        bundle = import_catalog(scenario)
        pair = bundle.shared_products["P-1001"]

        before_chunks = pair.first.xpath("./cat:chunk")
        assert len(before_chunks) == 1
        dropped_selector = before_chunks[0]
        dropped_node = dropped_selector.root
        dropped_serialized = dropped_selector.get()

        # Route A performs the native Parsel drop on the shared subtree.
        dropped_selector.drop()

        # The old list still holds the exact original object and serialization.
        assert before_chunks[0].root is dropped_node
        assert before_chunks[0].get() == dropped_serialized
        assert dropped_node.getparent() is None
        assert dropped_selector.root is dropped_node

        # Route B is the second Selector around the same product node and must
        # observe the tree after the deletion.
        assert pair.second.xpath("./cat:chunk").getall() == []
        assert pair.second.xpath("./cat:name/text()").getall() == ["补货商品甲"]
        assert pair.second.xpath("./cat:title/text()").getall() == [LABEL]

        # The document route now sees only the other product's chunk.
        assert bundle.outer.xpath("//cat:chunk/@sku").getall() == ["P-1002"]

        # The product node itself and the captured independent trees are intact.
        assert bundle.product_list[0].root is bundle.product_nodes["P-1001"]
        self._assert_independent_fragments_still_queryable(bundle)

    @pytest.mark.parametrize("order", [("P-1001", "P-1002"), ("P-1002", "P-1001")])
    def test_deletion_order_changes_positions_but_old_lists_keep_objects(
        self, order: tuple[str, ...]
    ) -> None:
        scenario = build_scenario(f"deletion-order-{'_'.join(order)}")
        bundle = import_catalog(scenario)
        old_product_list = bundle.product_list
        nodes = dict(bundle.product_nodes)
        dropped: list[str] = []

        for sku in order:
            target = bundle.outer.xpath(f"//cat:product[@sku='{sku}']")[0]
            target.drop()
            dropped.append(sku)

            assert nodes[sku].getparent() is None
            position = scenario.product(sku).position
            old_selector = old_product_list[position - 1]
            assert old_selector.root is nodes[sku]
            assert f'sku="{sku}"' in old_selector.get()
            assert _has_chunk(nodes[sku], scenario.ns_uri)

            # Every not-yet-dropped product is now the sole element child and
            # its live XPath position collapsed to product[1].
            for remaining_sku in ("P-1001", "P-1002"):
                if remaining_sku in dropped:
                    continue
                remaining_node = nodes[remaining_sku]
                if remaining_node.getparent() is None:
                    continue
                assert list(bundle.outer.root).index(remaining_node) == 0
                # The sole surviving same-name sibling no longer needs a
                # positional predicate in its tree path.
                path = bundle.outer.root.getroottree().getpath(remaining_node)
                assert path == "/cat:catalog/cat:product"

        assert bundle.outer.xpath("//cat:product").getall() == []
        assert list(bundle.outer.root) == []
        assert len(old_product_list) == 2
        assert old_product_list[0].root is nodes["P-1001"]
        assert old_product_list[1].root is nodes["P-1002"]
        assert LABEL in old_product_list[0].get()
        assert LABEL in old_product_list[1].get()

        self._assert_independent_fragments_still_queryable(bundle)

    def test_remove_namespaces_on_shared_product_subtree_affects_both_routes(
        self,
    ) -> None:
        scenario = build_scenario("shared-remove-namespaces-nested")
        bundle = import_catalog(scenario)
        pair = bundle.shared_products["P-1001"]

        assert pair.second.xpath("./cat:title/text()").getall() == [LABEL]

        # One route strips namespaces from the shared product subtree.
        pair.first.remove_namespaces()

        # The other shared selector follows the mutated tree: prefixed queries
        # miss, bare queries hit the renamed local tags.
        assert pair.second.root.tag == "product"
        assert pair.second.xpath("./cat:title").getall() == []
        assert pair.second.xpath("./title/text()").getall() == [LABEL]

        # The document route sees the P1 subtree bare while P2 stays namespaced.
        assert bundle.outer.xpath("//cat:product/@sku").getall() == ["P-1002"]
        assert bundle.outer.xpath("//product/@sku").getall() == ["P-1001"]
        assert bundle.shared_products["P-1002"].first.xpath(
            "./cat:title/text()"
        ).getall() == [LABEL]

        # The independent fragment trees keep their own restock namespace.
        first_fragment = bundle.fragments["P-1001"]
        second_fragment = bundle.fragments["P-1002"]
        assert first_fragment.xml_selector.xpath("./r:title/text()").getall() == [LABEL]
        assert len(first_fragment.item_list) == 1
        assert len(second_fragment.item_list) == 0
        assert first_fragment.rich_html_selector.css("span.tag::text").getall() == [
            "加急"
        ]
        assert second_fragment.rich_html_selector.css("span.tag::text").getall() == [
            "常规"
        ]

    def test_remove_namespaces_on_shared_root_reshapes_outer_route(self) -> None:
        scenario = build_scenario("shared-remove-namespaces-root", encoding="gb18030")
        bundle = import_catalog(scenario, ingestion="bytes")

        assert len(bundle.shared_root.second.xpath("//cat:product")) == 2
        bundle.shared_root.first.remove_namespaces()

        assert bundle.shared_root.second.xpath("//cat:product").getall() == []
        assert bundle.shared_root.second.xpath("//product/@sku").getall() == [
            "P-1001",
            "P-1002",
        ]
        assert bundle.outer.xpath("//cat:title").getall() == []
        assert bundle.outer.xpath("//title/text()").getall() == [LABEL, LABEL]

        # The captured chunk characters survive the namespace strip and match
        # the generator source exactly.
        chunk_texts = bundle.outer.xpath("//chunk/text()").getall()
        assert chunk_texts[0] == scenario.product("P-1001").chunk_src
        assert chunk_texts[1] == scenario.product("P-1002").chunk_src

        self._assert_independent_fragments_still_queryable(bundle)


class TestMutationGuard:
    """The suite must separately kill the three named wrong import changes."""

    def test_graft_mutant_is_caught_by_root_origin_assertions(self) -> None:
        scenario = build_scenario("mutation-graft")
        reference = import_catalog(scenario)
        grafted = import_grafted_mutant(scenario)

        assert check_catalog_oracle(scenario, reference) == []
        violations = check_catalog_oracle(scenario, grafted)
        assert any(code.startswith("fragment-root-grafted") for code in violations)
        for sku in ("P-1001", "P-1002"):
            assert grafted.fragments[sku].xml_selector.root.getparent() is (
                grafted.outer.root
            )

    def test_graft_and_reference_return_same_flat_strings_but_differ_structurally(
        self,
    ) -> None:
        scenario = build_scenario("mutation-graft-flat-equality")
        reference = import_catalog(scenario)
        grafted = import_grafted_mutant(scenario)

        # The wrong implementation produces exactly the same flat extracted
        # strings (labels, item codes/text, HTML payloads)...
        assert _flat_extract(reference) == _flat_extract(grafted)
        # ...but root ownership / tree-origin assertions separate the pair.
        assert check_catalog_oracle(scenario, reference) == []
        graft_violations = check_catalog_oracle(scenario, grafted)
        assert any(
            code.startswith("fragment-root-grafted") for code in graft_violations
        )

        # Grafting also leaks the outer namespace into the fragment subtree
        # serialization, another serialized-value symptom of shared state.
        reference_item = reference.fragments["P-1001"].item_list[0].get()
        grafted_item = grafted.fragments["P-1001"].item_list[0].get()
        assert grafted_item != reference_item
        assert 'xmlns:cat="urn:gsb:catalog:2026"' in grafted_item
        assert "xmlns:cat" not in reference_item

    def test_reenveloped_mutant_is_caught_on_the_non_utf8_encoding_axis(self) -> None:
        gb_scenario = build_scenario("mutation-reenvelope-gb", encoding="gb18030")
        reference = import_catalog(gb_scenario)
        reenveloped = import_reenveloped_mutant(gb_scenario)

        assert check_catalog_oracle(gb_scenario, reference) == []
        violations = check_catalog_oracle(gb_scenario, reenveloped)
        assert any(code.startswith("fragment-label:P-1001") for code in violations)

        corrupted_title = (
            reenveloped.fragments["P-1001"].xml_selector.xpath("./r:title/text()").get()
        )
        assert isinstance(corrupted_title, str)
        assert corrupted_title != LABEL
        assert LABEL not in corrupted_title

        # On the UTF-8 axis the same faulty call happens to round-trip: this is
        # why the paired encoding change is required to expose the mistake.
        utf8_scenario = build_scenario("mutation-reenvelope-utf8", encoding="utf-8")
        reenveloped_utf8 = import_reenveloped_mutant(utf8_scenario)
        assert check_catalog_oracle(utf8_scenario, reenveloped_utf8) == []

    def test_stale_cross_tree_fill_is_caught_by_object_origin_and_missing(
        self,
    ) -> None:
        tree_a = build_scenario("mutation-stale-tree-a", encoding="utf-8")
        tree_b = build_scenario(
            "mutation-stale-tree-b", encoding="gb18030", ns_uri=CATALOG_NS_V2
        )

        reference_bundles = [import_catalog(tree_a), import_catalog(tree_b)]
        assert len(reference_bundles[1].fragments["P-1002"].item_list) == 0
        assert_catalog_oracle(tree_b, reference_bundles[1])

        stale_bundles = import_batch_with_stale_cross_tree_fill([tree_a, tree_b])
        stale_b = stale_bundles[1]
        filled = stale_b.fragments["P-1002"]
        previous_items = stale_bundles[0].fragments["P-1001"].item_list

        # The missing item was filled with the previous tree's exact list and
        # the exact original lxml objects held by that old list.
        assert filled.item_list is previous_items
        assert (
            filled.item_nodes[0] is stale_bundles[0].fragments["P-1001"].item_nodes[0]
        )
        with pytest.raises(ValueError, match="not in this tree"):
            stale_b.fragments["P-1002"].xml_selector.root.getroottree().getpath(
                filled.item_nodes[0]
            )

        violations = check_catalog_oracle(tree_b, stale_b)
        assert any(code.startswith("missing-item-filled:P-1002") for code in violations)

        # The stale fill even serializes to the same flat string as the current
        # tree's real empty item; only object origin and the missing-node
        # expectation distinguish it.
        assert filled.item_list.getall() == (
            stale_b.fragments["P-1001"].item_list.getall()
        )

    def test_all_three_named_changes_are_separately_detected(self) -> None:
        # Change 1: graft the independent fragment back onto the original tree.
        graft_scenario = build_scenario("acceptance-graft")
        graft_violations = check_catalog_oracle(
            graft_scenario, import_grafted_mutant(graft_scenario)
        )
        assert any(
            code.startswith("fragment-root-grafted") for code in graft_violations
        )

        # Change 2: re-interpret already decoded text through the envelope encoding.
        encoding_scenario = build_scenario("acceptance-encoding", encoding="gb18030")
        encoding_violations = check_catalog_oracle(
            encoding_scenario, import_reenveloped_mutant(encoding_scenario)
        )
        assert any(code.startswith("fragment-label:") for code in encoding_violations)

        # Change 3: fill this copy's missing item from the previous tree's match.
        first_tree = build_scenario("acceptance-stale-a")
        second_tree = build_scenario(
            "acceptance-stale-b", encoding="gb18030", ns_uri=CATALOG_NS_V2
        )
        stale_bundles = import_batch_with_stale_cross_tree_fill(
            [first_tree, second_tree]
        )
        stale_violations = check_catalog_oracle(second_tree, stale_bundles[1])
        assert any(
            code.startswith("missing-item-filled:P-1002") for code in stale_violations
        )


def _has_chunk(node: etree._Element, namespace_uri: str) -> bool:
    """Check a detached product node still carries its chunk child."""

    return node.find("./cat:chunk", namespaces={"cat": namespace_uri}) is not None
