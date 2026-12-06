"""Index and page parsing backed by Parsel Selector (the index is read by Parsel)."""

from __future__ import annotations

from urllib.parse import urljoin

from parsel import Selector

from .model import IndexDoc, PageDoc, RecordRow, RegionDecl, record_sha256


def parse_index(html: str, source_url: str, catalog: str) -> IndexDoc:
    selector = Selector(text=html)
    title = (selector.css("title::text").get() or "").strip()
    regions: list[RegionDecl] = []
    region_nodes = selector.css("ul#region-list > li.region")
    for position, item in enumerate(region_nodes):
        link = item.css("a.region-link")
        href_raw = link.css("::attr(href)").get()
        if not href_raw:
            raise ValueError(f"region {item.attrib.get('data-region')} has no link href")
        link_text = " ".join(text.strip() for text in link.css("::text").getall() if text.strip())
        regions.append(
            RegionDecl(
                catalog=catalog,
                region=item.attrib["data-region"],
                position=position,
                link_text=link_text,
                href=urljoin(source_url, href_raw),
                range_start=item.attrib["data-range-start"],
                range_end=item.attrib["data-range-end"],
                pages=int(item.attrib["data-pages"]),
                page_size=int(item.attrib["data-page-size"]),
            )
        )
    if not regions:
        raise ValueError(f"no region declarations found in index {source_url}")
    return IndexDoc(catalog=catalog, source_url=source_url, title=title, regions=regions)


def parse_page(html: str, url: str) -> PageDoc:
    selector = Selector(text=html)
    pager = selector.css("nav.pager")

    def pager_attr(name: str) -> str | None:
        return pager.css(f"::attr({name})").get()

    rows: list[RecordRow] = []
    for row_node in selector.css("table.records tbody tr[data-record-id]"):
        record_id = row_node.attrib["data-record-id"]
        title = (row_node.css("td.c-title::text").get() or "").strip()
        body = (row_node.css("td.c-body::text").get() or "").strip()
        declared_sha = row_node.attrib.get("data-sha256", "")
        actual_sha = record_sha256(record_id, title, body)
        if declared_sha and declared_sha != actual_sha:
            raise ValueError(f"content hash mismatch for {record_id} on {url}")
        rows.append(RecordRow(record_id=record_id, title=title, body=body, sha256=actual_sha))
    if not rows:
        raise ValueError(f"no record rows found on page {url}")
    page_attr = pager_attr("data-page")
    total_attr = pager_attr("data-total-pages")
    return PageDoc(
        url=url,
        catalog=pager_attr("data-catalog"),
        region=pager_attr("data-region"),
        page=int(page_attr) if page_attr else None,
        total_pages=int(total_attr) if total_attr else None,
        rows=rows,
    )


def parse_page_or_raise(html: str, url: str, expected_region: str, expected_page: int) -> PageDoc:
    page = parse_page(html, url)
    if page.region != expected_region or page.page != expected_page:
        raise ValueError(
            f"page identity mismatch on {url}: "
            f"got {page.catalog}/{page.region}#{page.page}, "
            f"expected {expected_region}#{expected_page}"
        )
    return page
