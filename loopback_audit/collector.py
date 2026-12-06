"""Parsel-based collector for the loopback restock double.

Successors are always derived from the parsed page, never from the cursor
literal. East pages are XML indexes (``//next/@href``); west pages are HTML
forms (``form.pager input[name=cursor]`` + form action).

A fetch may be shared between catalogs only through the compatibility table
in :mod:`evidence`; the collector itself only exposes the raw ingredients
(request expression, parser expression, body fingerprint) that table consumes.
"""

from __future__ import annotations

import hashlib
import time
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from parsel import Selector


@dataclass(frozen=True)
class PageIdentity:
    """What the page actually is, after Parsel parsing."""

    region: str
    cursor: int
    kind: str
    rows: tuple[str, ...]
    successor: str | None
    successor_cursor: int | None
    terminal: bool


@dataclass(frozen=True)
class FetchRecord:
    seq: int
    url: str
    requested_at: float
    received_at: float
    status: int
    content_type: str
    region: str
    cursor: int | None
    rows: tuple[str, ...]
    successor: str | None
    body_sha1: str
    parser_expr: str

    @property
    def request_expr(self) -> str:
        parts = urlsplit(self.url)
        return f"GET {parts.path}?{parts.query}"

    def identity(self) -> PageIdentity:
        successor_cursor = None
        if self.successor is not None:
            successor_cursor = int(parse_qs(urlsplit(self.successor).query)["cursor"][0])
        return PageIdentity(
            region=self.region,
            cursor=self.cursor if self.cursor is not None else -1,
            kind="xml" if "xml" in self.content_type else "html",
            rows=self.rows,
            successor=self.successor,
            successor_cursor=successor_cursor,
            terminal=self.successor is None,
        )


def _with_cursor(base_url: str, region: str, cursor: int) -> str:
    return f"{base_url}/{region}/page?" + urlencode({"cursor": cursor})


def parse_body(content_type: str, body: bytes, region: str, cursor: int | None) -> PageIdentity:
    text = body.decode("utf-8")
    if "xml" in content_type:
        sel = Selector(text=text, type="xml")
        rows = tuple(sel.xpath("//item/sku/text()").getall())
        href = sel.xpath("//next/@href").get()
        terminal = sel.xpath("//next[@rel='terminal']").get() is not None
        successor = None if terminal else href
        expr = "xml:xpath //next/@href (terminal when //next[@rel='terminal'])"
    else:
        sel = Selector(text=text)
        rows = tuple(sel.css("ul.listing li.product span.sku::text").getall())
        action = sel.css("form.pager::attr(action)").get()
        value = sel.css("form.pager input[name='cursor']::attr(value)").get()
        if action is None or value is None:
            successor = None  # terminal form has no action/input
        else:
            successor = f"{action}?cursor={value}"
        expr = "html:css form.pager::attr(action) + input[name=cursor]::attr(value)"

    successor_cursor = None
    if successor is not None:
        successor_cursor = int(parse_qs(urlsplit(successor).query)["cursor"][0])
    return PageIdentity(
        region=region,
        cursor=cursor if cursor is not None else -1,
        kind="xml" if "xml" in content_type else "html",
        rows=rows,
        successor=successor,
        successor_cursor=successor_cursor,
        terminal=successor is None,
    ), expr


class Collector:
    def __init__(self, base_url: str, opener: urllib.request.OpenerDirector | None = None):
        self.base_url = base_url.rstrip("/")
        self.opener = opener
        self.records: list[FetchRecord] = []
        self._seq = 0
        # url -> FetchRecord: models a network response reused without a new
        # request. Only callers that pass the compatibility check may hit it.
        self._shared_cache: dict[str, FetchRecord] = {}

    def fetch(self, url: str, *, allow_shared: bool = False) -> FetchRecord:
        if allow_shared and url in self._shared_cache:
            cached = self._shared_cache[url]
            record = FetchRecord(
                seq=self._next_seq(),
                url=url,
                requested_at=cached.requested_at,
                received_at=cached.received_at,
                status=cached.status,
                content_type=cached.content_type,
                region=cached.region,
                cursor=cached.cursor,
                rows=cached.rows,
                successor=cached.successor,
                body_sha1=cached.body_sha1,
                parser_expr=cached.parser_expr + " [shared, no new request]",
            )
            self.records.append(record)
            return record

        requested_at = time.time()
        open_url = self.opener.open if self.opener is not None else urllib.request.urlopen
        with open_url(url, timeout=5) as resp:
            body = resp.read()
            status = resp.status
            content_type = resp.headers.get_content_type()
        received_at = time.time()
        parts = urlsplit(url)
        region = parts.path.strip("/").split("/")[0]
        cursor_raw = parse_qs(parts.query).get("cursor", [None])[0]
        cursor = int(cursor_raw) if cursor_raw is not None else None
        identity, expr = parse_body(content_type, body, region, cursor)
        record = FetchRecord(
            seq=self._next_seq(),
            url=url,
            requested_at=requested_at,
            received_at=received_at,
            status=status,
            content_type=content_type,
            region=region,
            cursor=cursor,
            rows=identity.rows,
            successor=identity.successor,
            body_sha1=hashlib.sha1(body).hexdigest(),
            parser_expr=expr,
        )
        self.records.append(record)
        self._shared_cache[url] = record
        return record

    def crawl(self, region: str) -> list[FetchRecord]:
        """Follow Parsel-derived successors until a terminal page."""
        url = f"{self.base_url}/{region}"
        out: list[FetchRecord] = []
        seen: set[str] = set()
        while url not in seen:
            seen.add(url)
            record = self.fetch(url)
            out.append(record)
            identity = record.identity()
            if identity.terminal:
                break
            if not identity.successor:
                raise RuntimeError(f"non-terminal page without successor: {url}")
            url = self.base_url + identity.successor
        return out

    def fetch_cursor(self, region: str, cursor: int, *, allow_shared: bool = False) -> FetchRecord:
        return self.fetch(_with_cursor(self.base_url, region, cursor), allow_shared=allow_shared)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    @staticmethod
    def join(base_url: str, successor_path: str) -> str:
        return base_url.rstrip("/") + successor_path

    def url_of(self, path_with_query: str) -> str:
        if path_with_query.startswith("http"):
            return path_with_query
        return self.base_url + (path_with_query if path_with_query.startswith("/") else "/" + path_with_query)
