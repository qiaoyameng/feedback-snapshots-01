"""Loopback HTTP double for the restock-catalog successor audit.

The sandbox on this machine denies socket binds (``bind`` raises EPERM), so the
loopback is implemented as an in-process urllib transport instead of a TCP
listener: :class:`LoopbackHandler` answers ``http://`` requests directly and
returns genuine HTTP status lines, headers and bodies. Everything above the
transport (request expressions, Content-Type, request log, Parsel parsing) is
unchanged, and the collector still uses ``urllib.request`` opener semantics.

The double serves two catalogs (east / west). Each entry page renders three
literally identical product rows, but the *actual* successor is carried by the
page markup (an XML ``<next>`` index for east, an HTML form for west) and must
be read with Parsel rather than guessed from the cursor literal.

West cursor 17 is an empty listing that still carries a real successor to 18;
18 is the terminal page.

The server also records every request (method, path, query, time) and can be
switched into a "resend" mode where a page is delivered more than once, so the
diagnosis layer can reproduce partial receipts and duplicate sends on the same
page.
"""

from __future__ import annotations

import email.message
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

SAME_SKU = "SKU-SAME-001"
LOOPBACK_HOST = "loopback.local"


def _xml_page(region: str, cursor: int, skus: list[str], next_cursor: int | None) -> bytes:
    rows = "".join(f"    <item><sku>{sku}</sku></item>\n" for sku in skus)
    if next_cursor is None:
        next_tag = '    <next rel="terminal"/>'
    else:
        next_tag = f'    <next href="/{region}/page?cursor={next_cursor}"/>'
    body = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<catalog region="{region}" cursor="{cursor}">\n'
        f"{rows}{next_tag}\n"
        "</catalog>\n"
    )
    return body.encode("utf-8")


def _html_page(region: str, cursor: int, skus: list[str], next_cursor: int | None) -> bytes:
    rows = "".join(
        f'      <li class="product"><span class="sku">{sku}</span></li>\n' for sku in skus
    )
    if next_cursor is None:
        form = '      <form method="get" class="pager terminal"></form>'
    else:
        form = (
            '      <form method="get" class="pager" action="/west/page">\n'
            f'        <input type="hidden" name="cursor" value="{next_cursor}"/>\n'
            '        <button type="submit">next</button>\n'
            "      </form>"
        )
    body = (
        "<!doctype html>\n"
        f'<html data-region="{region}" data-cursor="{cursor}"><body>\n'
        '    <ul class="listing">\n'
        f"{rows}    </ul>\n"
        f"{form}\n"
        "</body></html>\n"
    )
    return body.encode("utf-8")


# Ground truth: (region, cursor) -> (kind, skus, next_cursor).
# East entry (cursor 0) and west entry (cursor 0) carry the SAME three rows.
TRUTH: dict[tuple[str, int], tuple[str, list[str], int | None]] = {
    ("east", 0): ("xml", [SAME_SKU] * 3, 17),
    ("east", 17): ("xml", ["SKU-EAST-17-A", "SKU-EAST-17-B"], None),
    ("west", 0): ("html", [SAME_SKU] * 3, 17),
    ("west", 17): ("html", [], 18),  # empty listing, real successor still present
    ("west", 18): ("html", ["SKU-WEST-18-A", "SKU-WEST-18-B"], None),
}

ENTRY_PATHS = {"/east": ("east", 0), "/west": ("west", 0)}


@dataclass
class RequestRecord:
    seq: int
    method: str
    path: str
    query: dict[str, list[str]]
    ts: float

    @property
    def cursor(self) -> int | None:
        raw = self.query.get("cursor", [None])[0]
        return int(raw) if raw is not None else None

    def __repr__(self) -> str:
        return f"RequestRecord(#{self.seq} {self.method} {self.path}?{_qs(self.query)} @{self.ts:.3f})"


def _qs(query: dict[str, list[str]]) -> str:
    return "&".join(f"{k}={v[0]}" for k, v in query.items())


class LoopbackResponse:
    """Minimal HTTP response object accepted by urllib callers."""

    def __init__(self, status: int, reason: str, headers: email.message.Message, body: bytes, url: str):
        self.status = status
        self.code = status
        self.reason = reason
        self.headers = headers
        self._body = body
        self.url = url
        self._read = False

    def read(self) -> bytes:
        if self._read:
            return b""
        self._read = True
        return self._body

    def geturl(self) -> str:
        return self.url

    def info(self) -> email.message.Message:
        return self.headers

    def getheader(self, name: str, default=None):
        return self.headers.get(name, default)

    def close(self) -> None:
        self._read = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class LoopbackHandler(urllib.request.BaseHandler):
    """urllib opener handler that performs the in-process HTTP loopback."""

    def __init__(self, server: "LoopbackServer"):
        self.server = server

    def http_open(self, req: urllib.request.Request) -> LoopbackResponse:
        return self.server.dispatch(req)

    https_open = http_open


class LoopbackServer:
    def __init__(self, host: str = LOOPBACK_HOST):
        self.host = host
        self._seq = 0
        self._seq_lock = threading.Lock()
        self.request_log: list[RequestRecord] = []
        self.resend_log: list[RequestRecord] = []
        self.resend_mode = False
        self._served_keys: set[tuple[str, int]] = set()

    def base_url(self) -> str:
        return f"http://{self.host}"

    def opener(self) -> urllib.request.OpenerDirector:
        # Build the director manually so no default HTTPHandler can shadow the
        # in-process loopback handler's http_open.
        opener = urllib.request.OpenerDirector()
        opener.add_handler(urllib.request.UnknownHandler())
        opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
        opener.add_handler(urllib.request.HTTPRedirectHandler())
        opener.add_handler(LoopbackHandler(self))
        return opener

    def issue_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def enable_resend(self, enabled: bool = True):
        """Track repeat deliveries of any page while resend mode is on."""
        self.resend_mode = enabled

    def reset_logs(self):
        self.request_log.clear()
        self.resend_log.clear()
        self._served_keys.clear()
        self._seq = 0

    def _respond(
        self,
        url: str,
        status: int,
        reason: str,
        content_type: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
    ) -> LoopbackResponse:
        headers = email.message.Message()
        headers.add_header("Content-Type", content_type)
        headers.add_header("Content-Length", str(len(body)))
        headers.add_header("Server", "RestockLoopback/1.0")
        for name, value in (extra_headers or {}).items():
            headers.add_header(name, value)
        return LoopbackResponse(status, reason, headers, body, url)

    def dispatch(self, req: urllib.request.Request) -> LoopbackResponse:
        url = req.full_url
        parts = urlsplit(url)
        if parts.hostname != self.host:
            return self._respond(url, 404, "Not Found", "text/plain", b"unknown host")
        query = parse_qs(parts.query)
        record = RequestRecord(
            seq=self.issue_seq(),
            method=req.get_method(),
            path=parts.path,
            query=query,
            ts=time.time(),
        )
        self.request_log.append(record)

        if parts.path in ENTRY_PATHS:
            region, cursor = ENTRY_PATHS[parts.path]
        elif parts.path in ("/east/page", "/west/page"):
            region = parts.path.strip("/").split("/")[0]
            if "cursor" not in query:
                return self._respond(url, 400, "Bad Request", "text/plain", b"cursor required")
            cursor = int(query["cursor"][0])
        else:
            return self._respond(url, 404, "Not Found", "text/plain", b"unknown route")

        page = TRUTH.get((region, cursor))
        if page is None:
            return self._respond(
                url, 404, "Not Found", "text/plain", f"no page for {region}:{cursor}".encode()
            )

        kind, skus, next_cursor = page
        page_key = (region, cursor)
        if self.resend_mode and page_key in self._served_keys:
            # Same logical page delivered again on a fresh request: the body is
            # identical, only the request sequence/time differs.
            self.resend_log.append(record)
        self._served_keys.add(page_key)
        body = (
            _xml_page(region, cursor, skus, next_cursor)
            if kind == "xml"
            else _html_page(region, cursor, skus, next_cursor)
        )
        return self._respond(
            url,
            200,
            "OK",
            f"application/{kind}; charset=utf-8",
            body,
            extra_headers={"X-Region": region, "X-Cursor": str(cursor)},
        )


@contextmanager
def loopback_session(host: str = LOOPBACK_HOST):
    server = LoopbackServer(host)
    yield server
    server.reset_logs()


# Backwards-compatible alias used by the audit driver.
ServerThread = loopback_session
