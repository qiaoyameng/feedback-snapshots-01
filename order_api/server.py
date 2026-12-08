"""Local real-HTTP entry point for the order update scenario.

The routing logic lives in :class:`Application.dispatch`, which is fully
transport-agnostic: the stdlib :class:`http.server.ThreadingHTTPServer` handler
calls it over real TCP, and the verification harness can call it directly in
process (used by tests and sandboxes where loopback sockets are unavailable).
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .service import OrderUpdateService
from .store import OrderStore


class Application:
    """JSON HTTP application wrapping :class:`OrderUpdateService`."""

    def __init__(self, service: OrderUpdateService):
        self.service = service

    def dispatch(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str] | dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlparse(target)
        path = parsed.path.rstrip("/") or "/"
        header_map = {key.lower(): value for key, value in headers.items()}
        payload = self._parse_body(body)

        if method == "GET" and path == "/healthz":
            return self._json(200, {"ok": True, "service": "order-api"})

        if method == "GET" and path == "/orders":
            return self._json(200, self.service.list_orders())

        if method == "POST" and path == "/orders":
            receipt = self.service.create_order(payload)
            return self._receipt(receipt)

        lifecycle = re.fullmatch(r"/orders/([^/]+)/(reopen|close)", path)
        if method == "POST" and lifecycle is not None:
            order_key, action = lifecycle.groups()
            if action == "reopen":
                return self._receipt(self.service.reopen(order_key))
            return self._receipt(self.service.close(order_key))

        if method == "GET" and path.startswith("/orders/"):
            order_key = path[len("/orders/") :]
            if order_key and "/" not in order_key:
                return self._receipt(self.service.get_order(order_key))

        v2_grant = self._versioned_path(path, "/api/v2/orders/", "/approvals")
        if v2_grant is not None and method == "POST":
            order_key = v2_grant
            return self._receipt(
                self.service.issue_grant(order_key, payload, convention="v2")
            )

        v2_patch = self._versioned_path(path, "/api/v2/orders/", "/patches")
        if v2_patch is not None and method in ("POST", "PATCH", "PUT"):
            receipt = self.service.submit_v2(
                v2_patch,
                payload,
                grant_token=header_map.get("x-approval-grant")
                or (payload.get("grant") if isinstance(payload, dict) else None),
                idempotency_key=header_map.get("idempotency-key")
                or (
                    payload.get("idempotency_key")
                    if isinstance(payload, dict)
                    else None
                ),
                delay=_float_header(header_map, "x-scenario-delay"),
                fault=header_map.get("x-scenario-fault"),
            )
            return self._receipt(receipt)

        v1_grant = self._versioned_path(path, "/api/v1/orders/", "/approvals")
        if v1_grant is not None and method == "POST":
            return self._receipt(
                self.service.issue_grant(v1_grant, payload, convention="v1")
            )

        v1_patch = self._versioned_path(path, "/api/v1/orders/", "/patches")
        if v1_patch is not None and method in ("POST", "PATCH", "PUT"):
            receipt = self.service.submit_v1(
                v1_patch,
                payload,
                grant_token=header_map.get("x-approval-grant")
                or (payload.get("grant") if isinstance(payload, dict) else None),
                idempotency_key=header_map.get("idempotency-key")
                or (
                    payload.get("idempotency_key")
                    if isinstance(payload, dict)
                    else None
                ),
                delay=_float_header(header_map, "x-scenario-delay"),
                fault=header_map.get("x-scenario-fault"),
            )
            return self._receipt(receipt)

        internal_patch = self._versioned_path(path, "/internal/orders/", "/patch")
        if internal_patch is not None and method in ("POST", "PATCH", "PUT"):
            receipt = self.service.submit_internal(
                internal_patch,
                payload,
                idempotency_key=header_map.get("idempotency-key"),
            )
            return self._receipt(receipt)

        return self._json(
            404,
            {
                "ok": False,
                "errors": [
                    {"code": "not_found", "key": path, "messages": ["Unknown route."]}
                ],
            },
        )

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def _versioned_path(path: str, prefix: str, suffix: str) -> str | None:
        if path.startswith(prefix) and path.endswith(suffix):
            order_key = path[len(prefix) : -len(suffix)]
            if order_key and "/" not in order_key:
                return order_key
        return None

    @staticmethod
    def _parse_body(body: bytes) -> Any:
        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    @staticmethod
    def _json(status: int, payload: Any) -> tuple[int, dict[str, str], bytes]:
        encoded = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        return status, {"Content-Type": "application/json; charset=utf-8"}, encoded

    def _receipt(self, receipt: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        status = int(receipt.get("status", 200))
        return self._json(status, receipt)


def _float_header(headers: dict[str, str], name: str) -> float:
    raw = headers.get(name)
    if raw is None or raw == "":
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def build_application(state_dir: str) -> Application:
    """Wire a fresh application backed by ``state_dir/orders.json``."""
    store = OrderStore(f"{state_dir.rstrip('/')}/orders.json")
    service = OrderUpdateService(store)
    return Application(service)


def make_order_handler(app: Application) -> type[BaseHTTPRequestHandler]:
    """Build the stdlib HTTP handler class bound to ``app``."""

    class _OrderHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _dispatch(self) -> None:
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = self.rfile.read(length) if length > 0 else b""
            try:
                status, response_headers, payload = app.dispatch(
                    self.command, self.path, dict(self.headers), body
                )
            except Exception as exc:  # noqa: BLE001 - keep the server alive
                status = 500
                response_headers = {"Content-Type": "application/json; charset=utf-8"}
                payload = json.dumps(
                    {
                        "ok": False,
                        "status": 500,
                        "errors": [{"code": "internal", "messages": [repr(exc)]}],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            self.send_response(status)
            for key, value in response_headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        do_GET = _dispatch  # type: ignore[assignment]
        do_POST = _dispatch  # type: ignore[assignment]
        do_PATCH = _dispatch  # type: ignore[assignment]
        do_PUT = _dispatch  # type: ignore[assignment]
        do_DELETE = _dispatch  # type: ignore[assignment]

        def log_message(self, *_args: Any) -> None:
            return

    return _OrderHandler


def build_server(
    app: Application, host: str = "127.0.0.1", port: int = 0
) -> ThreadingHTTPServer:
    """Create a real threaded HTTP server bound to ``host:port``.

    Port ``0`` selects an ephemeral port; read ``server.server_address[1]``
    after construction.  The server is single-process and shares one
    :class:`Application` (hence one store and one idempotency table) across
    all request threads.
    """
    handler_cls = make_order_handler(app)
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.daemon_threads = True
    return server


def serve_forever_in_thread(server: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(
        target=server.serve_forever, name="order-api-http", daemon=True
    )
    thread.start()
    return thread
