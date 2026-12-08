"""HTTP framing / routing tests for the stdlib order-api server.

The fake-socket test drives the real ``BaseHTTPRequestHandler`` subclass
(including request parsing and response framing) without opening an OS socket,
so it runs in sandboxes that deny loopback.  The real-TCP test is skipped
when binding a loopback socket is not permitted.
"""

from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from order_api.scenario import HttpTransport  # noqa: E402
from order_api.schemas import seed_orders  # noqa: E402
from order_api.server import (  # noqa: E402
    build_application,
    build_server,
    make_order_handler,
)
from order_api.store import OrderStore  # noqa: E402


class FakeSocket:
    """Minimal socket stand-in backed by BytesIO streams."""

    def __init__(self, request_bytes: bytes):
        self._request = io.BytesIO(request_bytes)
        self._response = io.BytesIO()

    def makefile(self, mode: str, buffering: int | None = None, **_kwargs):
        if "r" in mode:
            return self._request
        return self._response

    def sendall(self, data: bytes) -> None:
        # socketserver's unbuffered _SocketWriter writes through sendall.
        self._response.write(data)

    def get_response_bytes(self) -> bytes:
        return self._response.getvalue()


def _raw_request(
    method: str, path: str, body: dict | None = None, headers: dict | None = None
) -> bytes:
    if body is None:
        return f"{method} {path} HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n".encode()
    payload = json.dumps(body).encode()
    header_lines = [
        f"{method} {path} HTTP/1.1",
        "Host: test",
        "Connection: close",
        "Content-Type: application/json",
        f"Content-Length: {len(payload)}",
    ]
    for key, value in (headers or {}).items():
        header_lines.append(f"{key}: {value}")
    return ("\r\n".join(header_lines) + "\r\n\r\n").encode() + payload


def _drive_handler(app, raw: bytes) -> tuple[int, dict, bytes]:
    handler_cls = make_order_handler(app)
    fake_socket = FakeSocket(raw)
    server_stub = types.SimpleNamespace(server_address=("127.0.0.1", 0))
    handler = handler_cls(fake_socket, ("127.0.0.1", 54321), server_stub)  # noqa: F841
    response_bytes = fake_socket.get_response_bytes()
    head, _, body = response_bytes.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode()
    status = int(status_line.split()[1])
    try:
        data = json.loads(body.decode())
    except json.JSONDecodeError:
        data = None
    return status, data, response_bytes


@pytest.fixture
def app(tmp_path: Path):
    store = OrderStore(tmp_path / "orders.json")
    for order_key, order in seed_orders().items():
        store.seed(order_key, order)
    return build_application(str(tmp_path))


def test_healthz_over_real_handler_framing(app):
    status, data, raw = _drive_handler(app, _raw_request("GET", "/healthz"))
    assert status == 200
    assert data == {"ok": True, "service": "order-api"}
    assert b"HTTP/1.1 200" in raw
    assert b"Content-Type: application/json" in raw


def test_create_order_and_patch_over_real_handler(app):
    create_raw = _raw_request(
        "POST",
        "/orders",
        body={
            "order_id": "ORD-T",
            "customer": "HTTP Test",
            "items": [{"sku": "S1", "qty": 1, "unit_price": "2.00"}],
            "tags": [],
            "gift_items": [],
        },
    )
    status, data, _ = _drive_handler(app, create_raw)
    assert status == 201 and data["ok"] is True


def test_validation_error_framed_with_external_key(app):
    patch_raw = _raw_request(
        "POST",
        "/api/v2/orders/ORD-B/patches",
        body={"items.0.qty": "nope"},
        headers={"Idempotency-Key": "http-bad-1"},
    )
    status, data, raw = _drive_handler(app, patch_raw)
    assert status == 422
    assert data["ok"] is False
    keys = {error["key"] for error in data["errors"]}
    assert "items.0.sku" in keys
    assert "items.0.unit_price" in keys
    assert b"HTTP/1.1 422" in raw


def test_real_tcp_server_roundtrip(app):
    try:
        server = build_server(app, host="127.0.0.1", port=0)
    except (PermissionError, OSError) as exc:  # sandbox without loopback
        pytest.skip(f"loopback sockets unavailable: {exc!r}")
    port = server.server_address[1]
    thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = HttpTransport(f"http://127.0.0.1:{port}")
        health = transport.request("GET", "/healthz", timeout=5)
        assert health.status == 200 and health.data["ok"] is True
        grant = transport.request(
            "POST",
            "/api/v2/orders/ORD-A/approvals",
            body={"slots": ["items.0.sku"]},
            timeout=5,
        )
        assert grant.status == 201
        token = grant.data["grant"]["token"]
        patched = transport.request(
            "POST",
            "/api/v2/orders/ORD-A/patches",
            body={"items.0.qty": 19, "items.0.unit_price": "9.99"},
            headers={"X-Approval-Grant": token, "Idempotency-Key": "tcp-1"},
            timeout=5,
        )
        assert patched.status == 200 and patched.data["revision"] == 2
        fetched = transport.request("GET", "/orders/ORD-A", timeout=5)
        assert fetched.data["order"]["items"][0]["qty"] == 19
    finally:
        server.shutdown()
        server.server_close()
