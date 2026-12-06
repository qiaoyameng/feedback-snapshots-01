"""Deterministic offline HTTP transport with one scripted late response."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse


@dataclass(frozen=True)
class HttpResponse:
    url: str
    html: str
    status: int = 200
    late: bool = False


@dataclass(frozen=True)
class PendingResponse:
    request_id: str
    url: str


@dataclass
class OfflineTransport:
    site_root: Path

    def resolve_path(self, url: str) -> Path:
        parsed = urlparse(url)
        if parsed.scheme != "https":
            raise ValueError(f"offline transport only serves https fixture URLs, got {url!r}")
        if not parsed.hostname:
            raise ValueError(f"URL without host: {url!r}")
        path = self.site_root / parsed.hostname / parsed.path.lstrip("/")
        if not path.is_file():
            raise FileNotFoundError(f"no frozen fixture for {url} ({path})")
        return path

    def fetch(self, url: str) -> HttpResponse:
        path = self.resolve_path(url)
        return HttpResponse(url=url, html=path.read_text(encoding="utf-8"))


@dataclass
class LateResponseQueue:
    """Holds selected responses until the replay explicitly flushes them."""

    late_urls: set[str]
    pending: list[PendingResponse] = field(default_factory=list)
    delivered_urls: set[str] = field(default_factory=set)
    _counter: int = 0

    def hold_if_late(self, url: str) -> PendingResponse | None:
        if url in self.late_urls and url not in self.delivered_urls:
            self._counter += 1
            pending = PendingResponse(request_id=f"late-req-{self._counter:02d}", url=url)
            self.pending.append(pending)
            return pending
        return None

    def flush(self, transport: OfflineTransport) -> list[HttpResponse]:
        responses: list[HttpResponse] = []
        for pending in self.pending:
            response = transport.fetch(pending.url)
            responses.append(
                HttpResponse(url=response.url, html=response.html, status=response.status, late=True)
            )
            self.delivered_urls.add(pending.url)
        self.pending.clear()
        return responses
