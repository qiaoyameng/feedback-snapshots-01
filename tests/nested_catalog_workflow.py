"""Reference nested-fragment import pipeline and mutation variants.

This module encodes the pipeline the catalog parsing group wants to reuse:

* the outer catalog is parsed once, from either raw bytes plus encoding or
  already-decoded text;
* two :class:`~parsel.Selector` wrappers may share one captured lxml child
  node (shared document state);
* each nested chunk is read as Unicode characters and rebuilt as an
  independent XML :class:`~parsel.Selector` through the text path, so only the
  actual characters are parsed;
* XML-escaped HTML carried by fragment text/attributes is rebuilt as a
  separate HTML tree;
* deliveries are imported independently: matches from one tree are never
  reused to fill missing nodes in another delivery.

``check_catalog_oracle`` is the object/position-level expectation used by the
regression tests and by the mutation guard: it reads generator specs and the
actual lxml nodes (roots, parents, paths, indices, identities), never strings
reverse-computed from a tested ``getall()`` call.

The ``import_*_mutant`` functions are the three deliberately wrong paired
implementations named by the regression brief.  The mutation tests prove the
oracle distinguishes them even when their flat ``getall()`` output matches
the reference.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from lxml import etree
from lxml import html as lxml_html
from nested_catalog_fixtures import LABEL, RESTOCK_NS, CatalogScenario, ProductSpec

from parsel import Selector, SelectorList


@dataclass
class SharedPair:
    """Two Selectors that wrap the exact same captured lxml node."""

    node: etree._Element
    first: Selector
    second: Selector


@dataclass
class FragmentImport:
    """Everything imported for one product's restock fragment."""

    spec: ProductSpec
    source: str
    xml_selector: Selector
    rich_html_selector: Selector
    attr_html_selector: Selector
    outer_note_html_selector: Selector
    item_list: SelectorList[Selector]
    item_nodes: list[etree._Element] = field(default_factory=list)


@dataclass
class ImportedCatalog:
    """The result of importing one generated catalog delivery."""

    scenario: CatalogScenario
    ingestion: str
    outer: Selector
    product_list: SelectorList[Selector]
    product_nodes: dict[str, etree._Element]
    chunk_nodes: dict[str, etree._Element]
    shared_products: dict[str, SharedPair]
    shared_root: SharedPair
    fragments: dict[str, FragmentImport]


def _outer_selector(scenario: CatalogScenario, ingestion: str) -> Selector:
    if ingestion == "bytes":
        return Selector(
            body=scenario.outer_bytes,
            encoding=scenario.encoding,
            type="xml",
            namespaces=scenario.outer_namespaces,
        )
    if ingestion == "text":
        # The second integrator hands over already-decoded Python text.  Decode
        # the delivered bytes here the same way that integrator would have.
        decoded = scenario.outer_bytes.decode(scenario.encoding)
        if decoded != scenario.outer_text:
            raise RuntimeError("decoded fixture bytes do not match generator text")
        return Selector(
            text=decoded,
            type="xml",
            namespaces=scenario.outer_namespaces,
        )
    raise ValueError(f"unknown ingestion mode: {ingestion!r}")


def import_catalog(
    scenario: CatalogScenario, *, ingestion: str = "bytes"
) -> ImportedCatalog:
    """Import one scenario with the correct, isolation-preserving pipeline."""

    outer = _outer_selector(scenario, ingestion)
    prefix = scenario.ns_prefix

    product_list = outer.xpath(f"//{prefix}:product")
    product_nodes: dict[str, etree._Element] = {}
    chunk_nodes: dict[str, etree._Element] = {}
    shared_products: dict[str, SharedPair] = {}
    fragments: dict[str, FragmentImport] = {}

    for product_selector in product_list:
        product_node = product_selector.root
        assert isinstance(product_node, etree._Element)
        sku = product_node.get("sku")
        assert sku is not None
        spec = scenario.product(sku)
        product_nodes[sku] = product_node

        # Two independent Selector wrappers around the SAME lxml child node.
        shared_products[sku] = SharedPair(
            node=product_node,
            first=Selector(
                root=product_node,
                type="xml",
                namespaces=scenario.outer_namespaces,
            ),
            second=Selector(
                root=product_node,
                type="xml",
                namespaces=scenario.outer_namespaces,
            ),
        )

        chunk_selector = product_selector.xpath(f"./{prefix}:chunk")[0]
        chunk_node = chunk_selector.root
        assert isinstance(chunk_node, etree._Element)
        chunk_nodes[sku] = chunk_node

        # The nested chunk is extracted as Unicode characters.  lxml has
        # already undone the outer XML escaping here.
        source = chunk_selector.xpath("./text()").get()
        if not isinstance(source, str):
            raise RuntimeError(f"chunk text for {sku} is not a string")

        # Rebuild the fragment from the actual characters only.  The embedded
        # declaration is just part of the Unicode string; the text path feeds
        # those characters to the parser.
        fragment_selector = Selector(
            text=source,
            type="xml",
            namespaces=scenario.fragment_namespaces,
        )

        rich_html = fragment_selector.xpath("./r:summary/text()").get()
        if not isinstance(rich_html, str):
            raise RuntimeError(f"rich HTML payload for {sku} is not a string")
        rich_html_selector = Selector(text=rich_html, type="html")

        attr_html = fragment_selector.attrib["data-html"]
        attr_html_selector = Selector(text=attr_html, type="html")

        outer_note_html = product_node.get("note-html", "")
        outer_note_html_selector = Selector(text=outer_note_html, type="html")

        item_list = fragment_selector.xpath("./r:slots/r:slot/r:item")
        item_nodes = [
            selector.root
            for selector in item_list
            if isinstance(selector.root, etree._Element)
        ]

        fragments[sku] = FragmentImport(
            spec=spec,
            source=source,
            xml_selector=fragment_selector,
            rich_html_selector=rich_html_selector,
            attr_html_selector=attr_html_selector,
            outer_note_html_selector=outer_note_html_selector,
            item_list=item_list,
            item_nodes=item_nodes,
        )

    shared_root = SharedPair(
        node=outer.root,
        first=Selector(
            root=outer.root,
            type="xml",
            namespaces=scenario.outer_namespaces,
        ),
        second=Selector(
            root=outer.root,
            type="xml",
            namespaces=scenario.outer_namespaces,
        ),
    )

    return ImportedCatalog(
        scenario=scenario,
        ingestion=ingestion,
        outer=outer,
        product_list=product_list,
        product_nodes=product_nodes,
        chunk_nodes=chunk_nodes,
        shared_products=shared_products,
        shared_root=shared_root,
        fragments=fragments,
    )


def import_grafted_mutant(
    scenario: CatalogScenario, *, ingestion: str = "bytes"
) -> ImportedCatalog:
    """Faulty variant 1: rebuild the fragment but graft its root into the
    original outer tree, so the supposed independent tree shares document
    state with the outer parse."""

    bundle = import_catalog(scenario, ingestion=ingestion)
    for fragment in bundle.fragments.values():
        grafted = Selector(
            text=fragment.source,
            type="xml",
            namespaces=scenario.fragment_namespaces,
        )
        bundle.outer.root.append(grafted.root)
        fragment.xml_selector = grafted
        fragment.item_list = grafted.xpath("./r:slots/r:slot/r:item")
        fragment.item_nodes = [
            selector.root
            for selector in fragment.item_list
            if isinstance(selector.root, etree._Element)
        ]
    return bundle


def import_reenveloped_mutant(
    scenario: CatalogScenario, *, ingestion: str = "bytes"
) -> ImportedCatalog:
    """Faulty variant 2: take the already decoded Unicode fragment and push it
    through the envelope bytes path labelled with the outer delivery encoding
    (the characters are UTF-8 encoded by ``str.encode`` but the loader is told
    the envelope charset)."""

    bundle = import_catalog(scenario, ingestion=ingestion)
    for fragment in bundle.fragments.values():
        misencoded = fragment.source.encode("utf-8")
        reenveloped = Selector(
            body=misencoded,
            encoding=scenario.encoding,
            type="xml",
            namespaces=scenario.fragment_namespaces,
        )
        fragment.xml_selector = reenveloped
        rich_html = reenveloped.xpath("./r:summary/text()").get() or ""
        fragment.rich_html_selector = Selector(text=rich_html, type="html")
        attr_html = reenveloped.attrib.get("data-html", "")
        fragment.attr_html_selector = Selector(text=attr_html, type="html")
        fragment.item_list = reenveloped.xpath("./r:slots/r:slot/r:item")
        fragment.item_nodes = [
            selector.root
            for selector in fragment.item_list
            if isinstance(selector.root, etree._Element)
        ]
    return bundle


def import_batch_with_stale_cross_tree_fill(
    scenarios: list[CatalogScenario],
) -> list[ImportedCatalog]:
    """Faulty variant 3: process several deliveries with one label-keyed match
    cache.  A product whose sub-item node is missing in the current tree is
    filled with the previous tree's cached SelectorList."""

    bundles = [import_catalog(scenario) for scenario in scenarios]
    cached_items_by_label: dict[str, SelectorList[Selector]] = {}
    for bundle in bundles:
        current_items_by_label: dict[str, SelectorList[Selector]] = {}
        for fragment in bundle.fragments.values():
            if fragment.spec.has_empty_subitem:
                current_items_by_label[fragment.spec.label] = fragment.item_list
            elif (
                not fragment.item_list and fragment.spec.label in cached_items_by_label
            ):
                stale_list = cached_items_by_label[fragment.spec.label]
                fragment.item_list = stale_list
                fragment.item_nodes = [
                    selector.root
                    for selector in stale_list
                    if isinstance(selector.root, etree._Element)
                ]
        cached_items_by_label = current_items_by_label
    return bundles


def check_catalog_oracle(
    scenario: CatalogScenario, bundle: ImportedCatalog
) -> list[str]:
    """Return violation codes for *bundle* against the generator spec.

    An empty list means every root type, position, identity, empty/missing
    distinction and serialized text expectation holds.  The checks use the
    captured lxml objects and generator positions; they never parse
    ``getall()`` strings back into expectations.
    """

    violations: list[str] = []
    prefix = scenario.ns_prefix

    if bundle.outer.type != "xml" or not isinstance(bundle.outer.root, etree._Element):
        violations.append("outer-root-type")
    elif bundle.outer.root.tag != f"{{{scenario.ns_uri}}}catalog":
        violations.append("outer-root-tag")

    outer_titles = bundle.outer.xpath(f"//{prefix}:title/text()").getall()
    if outer_titles != [LABEL, LABEL]:
        violations.append(f"outer-titles:{outer_titles!r}")

    if bundle.shared_root.first.root is not bundle.outer.root:
        violations.append("shared-root-first-identity")
    if bundle.shared_root.second.root is not bundle.outer.root:
        violations.append("shared-root-second-identity")
    if bundle.shared_root.first is bundle.shared_root.second:
        violations.append("shared-root-wrappers-alias")

    outer_tree = bundle.outer.root.getroottree()

    for spec in scenario.products:
        sku = spec.sku
        node = bundle.product_nodes.get(sku)
        if not isinstance(node, etree._Element):
            violations.append(f"product-node-missing:{sku}")
            continue
        if node.tag != f"{{{scenario.ns_uri}}}product":
            violations.append(f"product-tag:{sku}")
        if node.get("sku") != sku:
            violations.append(f"product-sku:{sku}")
        if node.get("position") != str(spec.position):
            violations.append(f"product-position-attr:{sku}")
        expected_path = f"/{prefix}:catalog/{prefix}:product[{spec.position}]"
        try:
            actual_path = outer_tree.getpath(node)
        except ValueError:
            actual_path = "<not-in-outer-tree>"
        if actual_path != expected_path:
            violations.append(f"product-path:{sku}:{actual_path}!={expected_path}")
        parent = node.getparent()
        if parent is None or list(parent).index(node) != spec.position - 1:
            violations.append(f"product-sibling-index:{sku}")

        old_list_selector = bundle.product_list[spec.position - 1]
        if old_list_selector.root is not node:
            violations.append(f"old-product-list-object:{sku}")

        pair = bundle.shared_products.get(sku)
        if pair is None:
            violations.append(f"shared-pair-missing:{sku}")
        else:
            if pair.node is not node:
                violations.append(f"shared-pair-node:{sku}")
            if pair.first.root is not node or pair.second.root is not node:
                violations.append(f"shared-pair-root-identity:{sku}")
            if pair.first is pair.second:
                violations.append(f"shared-pair-wrappers-alias:{sku}")
            if pair.first.namespaces.get(prefix) != scenario.ns_uri:
                violations.append(f"shared-pair-namespace:{sku}")

        chunk_node = bundle.chunk_nodes.get(sku)
        if (
            not isinstance(chunk_node, etree._Element)
            or chunk_node.text != spec.chunk_src
        ):
            violations.append(f"chunk-source:{sku}")

        fragment = bundle.fragments.get(sku)
        if fragment is None:
            violations.append(f"fragment-missing:{sku}")
            continue
        if fragment.source != spec.chunk_src:
            violations.append(f"fragment-source-chars:{sku}")

        fragment_root = fragment.xml_selector.root
        if fragment.xml_selector.type != "xml" or not isinstance(
            fragment_root, etree._Element
        ):
            violations.append(f"fragment-root-type:{sku}")
        else:
            if fragment_root.tag != f"{{{RESTOCK_NS}}}restock":
                violations.append(f"fragment-root-tag:{sku}:{fragment_root.tag}")
            grafted_into_outer = False
            try:
                outer_tree.getpath(fragment_root)
            except ValueError:
                grafted_into_outer = False
            else:
                grafted_into_outer = True
            if fragment_root.getparent() is not None or grafted_into_outer:
                violations.append(f"fragment-root-grafted:{sku}")
            fragment_tree = fragment_root.getroottree()
            title_nodes = fragment.xml_selector.xpath("./r:title")
            title_texts = [selector.root.text for selector in title_nodes]
            if title_texts != [spec.label]:
                violations.append(f"fragment-label:{sku}:{title_texts!r}")

            if spec.has_empty_subitem:
                if len(fragment.item_list) != 1:
                    violations.append(
                        f"empty-item-count:{sku}:{len(fragment.item_list)}"
                    )
                else:
                    item_node = fragment.item_list[0].root
                    if not isinstance(item_node, etree._Element):
                        violations.append(f"empty-item-root-type:{sku}")
                    else:
                        if item_node.tag != f"{{{RESTOCK_NS}}}item":
                            violations.append(f"empty-item-tag:{sku}")
                        if item_node.get("code") != spec.empty_item_code:
                            violations.append(f"empty-item-code:{sku}")
                        if item_node.text is not None:
                            violations.append(f"empty-item-has-text:{sku}")
                        text_matches = fragment.xml_selector.xpath(
                            "./r:slots/r:slot/r:item/text()"
                        ).getall()
                        if text_matches != []:
                            violations.append(
                                f"empty-item-text-matches:{sku}:{text_matches!r}"
                            )
                        try:
                            item_path = fragment_tree.getpath(item_node)
                        except ValueError:
                            item_path = "<not-in-fragment-tree>"
                        expected_item_path = "/r:restock/r:slots/r:slot/r:item"
                        if item_path != expected_item_path:
                            violations.append(
                                f"empty-item-path:{sku}:{item_path}!={expected_item_path}"
                            )
                        if fragment.item_list.get() is None:
                            violations.append(f"empty-item-serialized-null:{sku}")
            else:
                if len(fragment.item_list) != 0:
                    violations.append(f"missing-item-filled:{sku}")
                slots = fragment.xml_selector.xpath("./r:slots")
                if len(slots) != 1:
                    violations.append(f"missing-slots-container:{sku}:{len(slots)}")
                elif len(slots[0].root) != 0:  # type: ignore[arg-type]
                    violations.append(f"missing-slots-not-empty:{sku}")
                slot_matches = fragment.xml_selector.xpath("./r:slots/r:slot")
                if len(slot_matches) != 0:
                    violations.append(f"missing-slot-present:{sku}")
                if fragment.item_list.get() is not None:
                    violations.append(f"missing-item-serialized-value:{sku}")

        for html_selector, expected_texts, code in (
            (fragment.rich_html_selector, list(spec.rich_texts), "rich"),
            (fragment.attr_html_selector, [spec.attr_text], "attr"),
            (
                fragment.outer_note_html_selector,
                [spec.outer_note_text],
                "outer-note",
            ),
        ):
            if html_selector.type != "html" or not isinstance(
                html_selector.root, lxml_html.HtmlElement
            ):
                violations.append(f"html-root-type:{sku}:{code}")
            else:
                texts = html_selector.xpath("//text()").getall()
                if texts != expected_texts:
                    violations.append(
                        f"html-text:{sku}:{code}:{texts!r}!={expected_texts!r}"
                    )

    return violations


def assert_catalog_oracle(scenario: CatalogScenario, bundle: ImportedCatalog) -> None:
    """Assert the bundle satisfies every object/position expectation."""

    violations = check_catalog_oracle(scenario, bundle)
    if violations:
        raise AssertionError(
            "catalog oracle violations for "
            f"{scenario.scenario_id!r}/{bundle.ingestion!r}:\n- "
            + "\n- ".join(violations)
        )
