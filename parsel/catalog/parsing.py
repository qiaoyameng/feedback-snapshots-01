from __future__ import annotations

from urllib.parse import urljoin

from parsel import Selector
from parsel.catalog.model import BranchSpec, IssueIndex, PageInterpretation, Product


def sniff_media_type(body: bytes, content_type: str | None) -> str:
    """Decide whether a response body is parsed as XML or HTML."""
    if content_type:
        lowered = content_type.lower()
        if "xml" in lowered:
            return "xml"
        if "html" in lowered:
            return "html"
    head = body[:256].lstrip().lower()
    if head.startswith(b"<?xml"):
        return "xml"
    if head.startswith(b"<") and not head.startswith(b"<html") and b"xmlns" in head:
        return "xml"
    return "html"


def build_selector(
    body: bytes,
    content_type: str | None,
    url: str,
    forced: str | None = None,
) -> Selector:
    media = forced or sniff_media_type(body, content_type)
    return Selector(body=body, type=media, base_url=url)


def parse_index(
    body: bytes,
    content_type: str | None,
    url: str,
    issue: str,
    spec,
) -> IssueIndex:
    """Read the branches a catalog index declares for one issue."""
    selector = build_selector(body, content_type, url, spec.media)
    branches: list[BranchSpec] = []
    for node in selector.xpath(spec.index_branch_xpath):
        column = node.attrib["column"]
        face = node.attrib["face"]
        href = node.attrib["href"]
        params = {}
        page_value = node.attrib.get(spec.successor_param)
        if page_value is not None:
            params[spec.successor_param] = page_value
        branches.append(
            BranchSpec.declare(
                column=column,
                url=urljoin(url, href),
                params=params,
                face=face,
            )
        )
    return IssueIndex(catalog=spec.name, issue=issue, branches=tuple(branches))


def _first_text(node, query: str) -> str:
    value = node.xpath(query).get()
    return "" if value is None else value.strip()


def parse_page(
    body: bytes,
    content_type: str | None,
    url: str,
    spec,
    branch: BranchSpec,
) -> PageInterpretation:
    """Interpret one shared response through one catalog's own rules."""
    selector = build_selector(body, content_type, url, spec.media)

    face_present = True
    if spec.face_xpath:
        face_present = bool(selector.xpath(spec.face_xpath.format(face=branch.face)))

    products: list[Product] = []
    for position, node in enumerate(selector.xpath(spec.product_xpath), start=1):
        fields = {
            name: _first_text(node, query) for name, query in spec.field_queries.items()
        }
        sku = fields.get(spec.sku_field, "") or f"{branch.branch_id}:{position}"
        products.append(Product(sku=sku, position=position, fields=fields))

    successor_url: str | None = None
    successor_node = selector.xpath(spec.successor_xpath).get()
    if successor_node is not None:
        href = _successor_href(selector, spec.successor_xpath)
        if href:
            successor_url = urljoin(url, href)

    return PageInterpretation(
        products=tuple(products),
        successor_url=successor_url,
        face_present=face_present,
    )


def _successor_href(selector: Selector, successor_xpath: str) -> str | None:
    nodes = selector.xpath(successor_xpath)
    if not nodes:
        return None
    node = nodes[0]
    href = node.attrib.get("href")
    if href:
        return href
    text = node.get()
    return text.strip() or None
