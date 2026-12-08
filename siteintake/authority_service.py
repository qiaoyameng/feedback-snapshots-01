"""External issuance receipt service exposed over a real localhost HTTP API.

The intake resolves authorization and fetches equivalence/correction
receipts from this service over ordinary HTTP (real sockets), then verifies
the HMAC signatures itself.  The service is deliberately a separate process
component (a threaded HTTP server in the acceptance harness), standing in
for the site group's external issuance authority.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from siteintake.receipts import ReceiptAuthority


class ReceiptProvider:
    """Protocol implemented by HTTP and in-process receipt directories."""

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_authorization(
        self,
        business_source: str,
        issued_at: str,
        channel: str | None = None,
    ) -> dict[str, Any] | None:
        raise NotImplementedError


class LocalReceiptProvider(ReceiptProvider):
    def __init__(self, authority: ReceiptAuthority) -> None:
        self._authority = authority

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        return self._authority.get(receipt_id)

    def find_authorization(
        self,
        business_source: str,
        issued_at: str,
        channel: str | None = None,
    ) -> dict[str, Any] | None:
        return self._authority.find_authorization(business_source, issued_at, channel)


class HttpReceiptProvider(ReceiptProvider):
    """Client that fetches signed receipts from :class:`ExternalReceiptService`."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.calls: list[dict[str, str]] = []
        self._lock = threading.Lock()

    def _get_json(self, path: str) -> dict[str, Any] | None:
        import http.client

        parsed = urlparse(self.base_url)
        connection = http.client.HTTPConnection(
            parsed.hostname or "127.0.0.1",
            parsed.port or 80,
            timeout=self.timeout,
        )
        try:
            connection.request("GET", path, headers={"Accept": "application/json"})
            response = connection.getresponse()
            body = response.read()
            with self._lock:
                self.calls.append(
                    {"method": "GET", "path": path, "status": str(response.status)}
                )
            if response.status == 404:
                return None
            if response.status != 200:
                raise RuntimeError(
                    f"receipt service {path} returned {response.status}: {body[:200]!r}"
                )
            return json.loads(body.decode("utf-8"))
        finally:
            connection.close()

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        return self._get_json(f"/v1/receipts/{receipt_id}")

    def find_authorization(
        self,
        business_source: str,
        issued_at: str,
        channel: str | None = None,
    ) -> dict[str, Any] | None:
        query = {"business_source": business_source, "issued_at": issued_at}
        if channel:
            query["channel"] = channel
        encoded = "&".join(f"{key}={_quote(value)}" for key, value in query.items())
        payload = self._get_json(f"/v1/resolve-authorization?{encoded}")
        if payload is None:
            return None
        return payload.get("receipt")


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(str(value), safe="")


class _ReceiptHandler(BaseHTTPRequestHandler):
    server_version = "GSBIssuance/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # silence access logs
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler naming
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        if parsed.path.startswith("/v1/receipts/"):
            receipt_id = parsed.path[len("/v1/receipts/") :]
            authority: ReceiptAuthority = self.server.authority  # type: ignore[attr-defined]
            receipt = authority.get(receipt_id)
            if receipt is None:
                self._send_json(404, {"error": "receipt_not_found", "id": receipt_id})
            else:
                self._send_json(200, receipt)
            return
        if parsed.path == "/v1/resolve-authorization":
            query = parse_qs(parsed.query)
            source = query.get("business_source", [""])[0]
            issued_at = query.get("issued_at", [""])[0]
            channel = query.get("channel", [None])[0]
            authority = self.server.authority  # type: ignore[attr-defined]
            receipt = authority.find_authorization(source, issued_at, channel)
            if receipt is None:
                self._send_json(404, {"error": "no_applicable_authorization"})
            else:
                self._send_json(200, {"receipt": receipt})
            return
        self._send_json(404, {"error": "unknown_route", "path": parsed.path})


class ExternalReceiptService:
    """Threaded HTTP server hosting the external issuance authority."""

    def __init__(
        self, authority: ReceiptAuthority, host: str = "127.0.0.1", port: int = 0
    ) -> None:
        self.authority = authority
        self._server = ThreadingHTTPServer((host, port), _ReceiptHandler)
        self._server.authority = authority  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="gsb-receipt-service",
            daemon=True,
        )

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "ExternalReceiptService":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "ExternalReceiptService":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()
