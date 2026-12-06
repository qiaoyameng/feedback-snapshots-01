"""Paired fixture generator for the nested-fragment import regression.

The catalog team reuses Parsel's outer parse and imports nested chunks as
independent Selectors.  This module generates a deterministic catalog
delivery that exercises the interactions the regression suite pins down:

* one outer XML envelope delivered either as raw bytes plus an encoding or as
  already-decoded Python text;
* an outer XML namespace (the namespace URI is one of the paired axes);
* XML-escaped HTML carried both in fragment text and in an attribute, plus
  escaped HTML in an outer attribute;
* an embedded fragment XML declaration whose encoding label (``UTF-8``) can
  differ from the outer envelope encoding label (``GB18030``);
* two visually identical ``补货`` restock fragments for different products:
  the first contains a genuinely empty sub-item node, the second has no
  corresponding node at all;
* paired variants along three change axes: delivery encoding, namespace
  override (URI), and node deletion order (the order axis is driven by the
  test parametrization rather than by a separate document).

The generator only uses the standard library so the same fixtures can be
emitted as XML/JSON artifacts with ``python tests/nested_catalog_fixtures.py``
without importing Parsel.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

CATALOG_NS_V1 = "urn:gsb:catalog:2026"
CATALOG_NS_V2 = "urn:gsb:catalog:2027"
RESTOCK_NS = "urn:gsb:restock:2026"
CATALOG_PREFIX = "cat"
RESTOCK_PREFIX = "r"
LABEL = "补货"

_ENCODING_LABELS = {
    "utf-8": "UTF-8",
    "gb18030": "GB18030",
}


@dataclass(frozen=True)
class ProductSpec:
    """Static expectation data for one catalog product.

    Every expected value here is original fixture data (the source the
    generator wrote), never a string reverse-derived from a tested
    ``getall()`` result.
    """

    sku: str
    position: int
    outer_name: str
    label: str
    chunk_src: str
    has_empty_subitem: bool
    empty_item_code: str | None
    rich_html: str
    rich_texts: tuple[str, ...]
    attr_html: str
    attr_text: str
    outer_note_html: str
    outer_note_text: str


@dataclass(frozen=True)
class CatalogScenario:
    """One fully generated catalog delivery."""

    scenario_id: str
    encoding: str
    encoding_label: str
    ns_prefix: str
    ns_uri: str
    outer_text: str
    outer_bytes: bytes
    products: tuple[ProductSpec, ...] = field(default_factory=tuple)

    @property
    def outer_namespaces(self) -> dict[str, str]:
        """Namespace mapping for the outer envelope only."""

        return {self.ns_prefix: self.ns_uri}

    @property
    def fragment_namespaces(self) -> dict[str, str]:
        """Namespace mapping for rebuilt restock fragments."""

        return {RESTOCK_PREFIX: RESTOCK_NS}

    def product(self, sku: str) -> ProductSpec:
        for product in self.products:
            if product.sku == sku:
                return product
        raise KeyError(sku)


def _escaped_html(html: str) -> str:
    """Escape HTML so it can live as XML text or inside an XML attribute."""

    return xml_escape(html, {'"': "&quot;", "'": "&apos;"})


def _build_chunk(
    *,
    sku: str,
    with_empty_subitem: bool,
    rich_html: str,
    attr_html: str,
    embedded_encoding: str = "UTF-8",
) -> str:
    """Build the Unicode source of one nested restock fragment.

    The returned string is the exact character sequence carried by the outer
    ``<cat:chunk>`` text after the outer XML is parsed.  It starts with its
    own XML declaration, whose encoding label is independent of the outer
    envelope encoding.
    """

    rich_escaped = _escaped_html(rich_html)
    attr_escaped = _escaped_html(attr_html)
    if with_empty_subitem:
        subitem = (
            "    <r:slots>\n"
            '      <r:slot id="slot-1">\n'
            '        <r:item code="ITM-EMPTY-A1"></r:item>\n'
            "      </r:slot>\n"
            "    </r:slots>\n"
        )
        item_code_attribute = ' empty-item-code="ITM-EMPTY-A1"'
    else:
        # The container exists, but the slot/item nodes that correspond to
        # the empty sub-item in the paired fragment are absent entirely.
        subitem = "    <r:slots/>\n"
        item_code_attribute = ""
    return (
        f'<?xml version="1.0" encoding="{embedded_encoding}"?>\n'
        f'<{RESTOCK_PREFIX}:restock xmlns:{RESTOCK_PREFIX}="{RESTOCK_NS}" '
        f'sku="{sku}" kind="replenishment" data-html="{attr_escaped}"'
        f"{item_code_attribute}>\n"
        f"  <{RESTOCK_PREFIX}:title>{LABEL}</{RESTOCK_PREFIX}:title>\n"
        f"  <{RESTOCK_PREFIX}:summary>{rich_escaped}</{RESTOCK_PREFIX}:summary>\n"
        f"{subitem}"
        f"</{RESTOCK_PREFIX}:restock>\n"
    )


def _build_products() -> tuple[ProductSpec, ProductSpec]:
    rich_a = '<strong>补货提醒</strong><span class="tag">加急</span>'
    attr_a = "<em>属性中的HTML甲</em>"
    outer_note_a = "<b>外层属性中的转义HTML甲</b>"
    chunk_a = _build_chunk(
        sku="P-1001",
        with_empty_subitem=True,
        rich_html=rich_a,
        attr_html=attr_a,
    )
    product_a = ProductSpec(
        sku="P-1001",
        position=1,
        outer_name="补货商品甲",
        label=LABEL,
        chunk_src=chunk_a,
        has_empty_subitem=True,
        empty_item_code="ITM-EMPTY-A1",
        rich_html=rich_a,
        rich_texts=("补货提醒", "加急"),
        attr_html=attr_a,
        attr_text="属性中的HTML甲",
        outer_note_html=outer_note_a,
        outer_note_text="外层属性中的转义HTML甲",
    )

    rich_b = '<strong>补货提醒</strong><span class="tag">常规</span>'
    attr_b = "<em>属性中的HTML乙</em>"
    outer_note_b = "<b>外层属性中的转义HTML乙</b>"
    chunk_b = _build_chunk(
        sku="P-1002",
        with_empty_subitem=False,
        rich_html=rich_b,
        attr_html=attr_b,
    )
    product_b = ProductSpec(
        sku="P-1002",
        position=2,
        outer_name="补货商品乙",
        label=LABEL,
        chunk_src=chunk_b,
        has_empty_subitem=False,
        empty_item_code=None,
        rich_html=rich_b,
        rich_texts=("补货提醒", "常规"),
        attr_html=attr_b,
        attr_text="属性中的HTML乙",
        outer_note_html=outer_note_b,
        outer_note_text="外层属性中的转义HTML乙",
    )
    return product_a, product_b


PRODUCTS: tuple[ProductSpec, ...] = _build_products()


def build_scenario(
    scenario_id: str | None = None,
    *,
    encoding: str = "utf-8",
    ns_uri: str = CATALOG_NS_V1,
    ns_prefix: str = CATALOG_PREFIX,
    products: tuple[ProductSpec, ...] = PRODUCTS,
) -> CatalogScenario:
    """Build one catalog delivery.

    The outer document is assembled as Unicode text and then encoded with
    *encoding* for the raw-byte entry point.  The XML declaration advertises
    the same encoding label; the embedded chunk declarations always advertise
    ``UTF-8`` because the chunks are carried as decoded characters.
    """

    if encoding not in _ENCODING_LABELS:
        raise ValueError(f"unsupported fixture encoding: {encoding!r}")
    encoding_label = _ENCODING_LABELS[encoding]
    if scenario_id is None:
        ns_tag = ns_uri.rsplit("/", 1)[-1]
        scenario_id = f"{encoding}-{ns_tag}-{ns_prefix}"

    parts: list[str] = [
        f'<?xml version="1.0" encoding="{encoding_label}"?>',
        f'<{ns_prefix}:catalog xmlns:{ns_prefix}="{ns_uri}" '
        'batch="GSB-1109" generator="nested_catalog_fixtures">',
    ]
    for product in products:
        note_escaped = _escaped_html(product.outer_note_html)
        chunk_escaped = xml_escape(product.chunk_src)
        parts.append(
            f'<{ns_prefix}:product sku="{product.sku}" '
            f'position="{product.position}" note-html="{note_escaped}">'
            f"<{ns_prefix}:name>{product.outer_name}</{ns_prefix}:name>"
            f"<{ns_prefix}:title>{product.label}</{ns_prefix}:title>"
            f'<{ns_prefix}:chunk sku="{product.sku}" '
            f'fragment-encoding="UTF-8">{chunk_escaped}</{ns_prefix}:chunk>'
            f"</{ns_prefix}:product>"
        )
    parts.append(f"</{ns_prefix}:catalog>")
    outer_text = "".join(parts)
    outer_bytes = outer_text.encode(encoding)
    return CatalogScenario(
        scenario_id=scenario_id,
        encoding=encoding,
        encoding_label=encoding_label,
        ns_prefix=ns_prefix,
        ns_uri=ns_uri,
        outer_text=outer_text,
        outer_bytes=outer_bytes,
        products=products,
    )


def encoding_pair() -> tuple[CatalogScenario, CatalogScenario]:
    """Paired deliveries that differ only in the outer byte encoding."""

    return (
        build_scenario("pair-encoding-utf8", encoding="utf-8"),
        build_scenario("pair-encoding-gb18030", encoding="gb18030"),
    )


def namespace_pair() -> tuple[CatalogScenario, CatalogScenario]:
    """Paired deliveries that differ only in the outer namespace URI."""

    return (
        build_scenario("pair-namespace-v1", encoding="utf-8", ns_uri=CATALOG_NS_V1),
        build_scenario("pair-namespace-v2", encoding="utf-8", ns_uri=CATALOG_NS_V2),
    )


def regression_matrix() -> tuple[CatalogScenario, ...]:
    """All scenarios exercised by the parameterized pipeline oracle."""

    return (
        build_scenario("matrix-utf8-v1", encoding="utf-8", ns_uri=CATALOG_NS_V1),
        build_scenario("matrix-gb18030-v1", encoding="gb18030", ns_uri=CATALOG_NS_V1),
        build_scenario("matrix-utf8-v2", encoding="utf-8", ns_uri=CATALOG_NS_V2),
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_fixture_bundle(out_dir: str | Path) -> dict[str, object]:
    """Write the paired fixtures and a manifest under *out_dir*.

    Returns the manifest dictionary.  The output is deterministic: rerunning
    this function over the same directory rewrites byte-identical artifacts.
    """

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    utf8_v1 = build_scenario(
        "artifact-catalog-utf8-v1", encoding="utf-8", ns_uri=CATALOG_NS_V1
    )
    gb_v1 = build_scenario(
        "artifact-catalog-gb18030-v1", encoding="gb18030", ns_uri=CATALOG_NS_V1
    )
    utf8_v2 = build_scenario(
        "artifact-catalog-utf8-v2", encoding="utf-8", ns_uri=CATALOG_NS_V2
    )

    artifacts: dict[str, bytes] = {
        "catalog__utf-8__ns-v1.xml": utf8_v1.outer_bytes,
        "catalog__gb18030__ns-v1.xml": gb_v1.outer_bytes,
        "catalog__utf-8__ns-v2.xml": utf8_v2.outer_bytes,
    }
    for product in PRODUCTS:
        artifacts[f"chunk__{product.sku}.xml"] = product.chunk_src.encode("utf-8")

    for name, data in artifacts.items():
        (out / name).write_bytes(data)

    manifest: dict[str, object] = {
        "generator": "tests/nested_catalog_fixtures.py",
        "label": LABEL,
        "restock_namespace": RESTOCK_NS,
        "pairs": {
            "encoding": [
                {"file": "catalog__utf-8__ns-v1.xml", "encoding": "utf-8"},
                {"file": "catalog__gb18030__ns-v1.xml", "encoding": "gb18030"},
            ],
            "namespace": [
                {"file": "catalog__utf-8__ns-v1.xml", "namespace_uri": CATALOG_NS_V1},
                {"file": "catalog__utf-8__ns-v2.xml", "namespace_uri": CATALOG_NS_V2},
            ],
            "deletion_order": "driven by test_nested_fragment_import.py parametrization",
        },
        "artifacts": {
            name: {"sha256": _sha256(data), "bytes": len(data)}
            for name, data in sorted(artifacts.items())
        },
        "products": [
            {
                "sku": product.sku,
                "position": product.position,
                "label": product.label,
                "has_empty_subitem": product.has_empty_subitem,
                "empty_item_code": product.empty_item_code,
                "rich_texts": list(product.rich_texts),
                "attr_text": product.attr_text,
            }
            for product in PRODUCTS
        ],
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def generator_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate paired nested-fragment import fixtures."
    )
    parser.add_argument(
        "--out",
        default=str(Path(__file__).with_name("nested_catalog_paired_fixtures")),
        help="directory to write the XML/JSON bundle into",
    )
    args = parser.parse_args(argv)
    manifest = write_fixture_bundle(args.out)
    artifact_count = len(manifest["artifacts"])  # type: ignore[arg-type]
    print(f"Wrote {artifact_count} fixture artifacts and manifest to {args.out}")
    return 0


def main() -> None:
    raise SystemExit(generator_main())


if __name__ == "__main__":
    main()
