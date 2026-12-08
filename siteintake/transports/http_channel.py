"""HTTP CloudEvents channel: real localhost HTTP server + SDK HTTP binding."""

from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cloudevents.core.bindings import http as http_binding
from cloudevents.core.formats.json import JSONFormat
from siteintake.transports.producers import ChannelUnavailable

TRANSPORT_SITE_HEADER = "X-Transport-Site"
TRANSPORT_SITE_HEADER_ALIASES = ("Transport-Site", "Site")


class HttpChannelRuntime:
    """Threaded HTTP ingress that decodes via the SDK HTTP binding."""

    def __init__(self, system: Any, host: str = "127.0.0.1", port: int = 0) -> None:
        self._system = system
        self._host = host
        self._requested_port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._format = JSONFormat()
        self._lock = threading.Lock()
        self._last_port: int | None = None

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        assert self._last_port is not None, "HTTP channel not started"
        return self._last_port

    @property
    def host(self) -> str:
        return self._host

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    def start(self) -> "HttpChannelRuntime":
        with self._lock:
            if self._server is not None:
                return self

            runtime = self

            class _Handler(BaseHTTPRequestHandler):
                server_version = "GSBSiteHttp/1.0"
                protocol_version = "HTTP/1.1"

                def log_message(self, *args: Any) -> None:
                    return

                def do_POST(self) -> None:  # noqa: N802
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = self.rfile.read(length) if length else b""
                    headers = {key: value for key, value in self.headers.items()}
                    status, payload = runtime.handle_raw(headers, body)
                    response = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(response)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(response)
                    self.close_connection = True

            self._server = ThreadingHTTPServer(
                (self._host, self._requested_port), _Handler
            )
            self._server.runtime = self  # type: ignore[attr-defined]
            self._last_port = int(self._server.server_address[1])
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="gsb-http-channel",
                daemon=True,
            )
            self._thread.start()
        return self

    def stop(self) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def handle_raw(
        self, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        """Core ingress: build SDK HTTPMessage, extract markers, enqueue."""

        from cloudevents.core.bindings.http import HTTPMessage

        message = HTTPMessage(headers=dict(headers), body=body)
        markers: dict[str, str] = {}
        lowered = {key.lower(): value for key, value in headers.items()}
        for name in (
            TRANSPORT_SITE_HEADER.lower(),
            *[alias.lower() for alias in TRANSPORT_SITE_HEADER_ALIASES],
        ):
            if lowered.get(name):
                markers["transport_site"] = lowered[name]
                break
        self._system.submit("http", message, markers)
        return 202, {"accepted": True, "channel": "http"}

    def __enter__(self) -> "HttpChannelRuntime":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


class HttpCloudProducer:
    """Send a CloudEvent through the real HTTP binding over a TCP socket."""

    def __init__(self, runtime: HttpChannelRuntime, timeout: float = 15.0) -> None:
        self._runtime = runtime
        self._timeout = timeout
        self._format = JSONFormat()

    def send(
        self,
        event: Any,
        *,
        transport_site: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        message = http_binding.to_binary(event, self._format)
        headers = dict(message.headers)
        if transport_site is not None:
            headers[TRANSPORT_SITE_HEADER] = transport_site
        if extra_headers:
            headers.update(extra_headers)

        parsed_host = self._runtime.host
        connection = HTTPConnection(
            parsed_host, self._runtime.port, timeout=self._timeout
        )
        try:
            connection.request(
                "POST", "/cloudevents", body=message.body, headers=headers
            )
            response = connection.getresponse()
            body = response.read()
            if response.status >= 500:
                raise ChannelUnavailable(
                    f"HTTP channel status {response.status}: {body[:200]!r}"
                )
            try:
                ack = json.loads(body.decode("utf-8")) if body else {}
            except json.JSONDecodeError:
                ack = {"raw": body.decode("utf-8", errors="replace")}
            return {"status": response.status, "ack": ack, "headers": dict(headers)}
        except (OSError, ConnectionError) as exc:
            raise ChannelUnavailable(f"HTTP channel unreachable: {exc}") from exc
        finally:
            connection.close()

    def send_spec(self, spec: Any) -> dict[str, Any]:
        return self.send(
            spec.event,
            transport_site=spec.transport_site,
            extra_headers=spec.extra_markers,
        )
