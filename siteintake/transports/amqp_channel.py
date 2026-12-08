"""AMQP CloudEvents channel over a real TCP loopback framed carrier.

The CloudEvents <-> AMQP mapping uses the SDK's
``cloudevents.core.bindings.amqp`` binary converter (``cloudEvents_``
application properties + AMQP content-type property + JSON data section).
The TCP framing only carries the resulting ``AMQPMessage`` sections between
producer and ingress, mirroring a real AMQP 1.0 link.
"""

from __future__ import annotations

import base64
import json
import socket
import threading
from typing import Any

from cloudevents.core.bindings import amqp as amqp_binding
from cloudevents.core.bindings.amqp import AMQPMessage
from cloudevents.core.formats.json import JSONFormat
from siteintake.transports.framing import read_frame, write_frame
from siteintake.transports.producers import ChannelUnavailable

TRANSPORT_SITE_PROPERTY = "transport_site"


def encode_amqp_wire(message: AMQPMessage) -> dict[str, Any]:
    return {
        "properties": dict(message.properties),
        "application_properties": dict(message.application_properties),
        "application_data_b64": base64.b64encode(message.application_data).decode(
            "ascii"
        ),
    }


def decode_amqp_wire(wire: dict[str, Any]) -> AMQPMessage:
    return AMQPMessage(
        properties=dict(wire.get("properties") or {}),
        application_properties=dict(wire.get("application_properties") or {}),
        application_data=base64.b64decode(wire.get("application_data_b64", "")),
    )


class AmqpChannelRuntime:
    """TCP AMQP-mapped ingress with an accept thread and per-link threads."""

    def __init__(self, system: Any, host: str = "127.0.0.1", port: int = 0) -> None:
        self._system = system
        self._host = host
        self._requested_port = port
        self._listen_socket: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._running = threading.Event()
        self._connections: set[socket.socket] = set()
        self._connections_lock = threading.Lock()
        self._last_port: int | None = None

    @property
    def port(self) -> int:
        if self._listen_socket is not None:
            return int(self._listen_socket.getsockname()[1])
        assert self._last_port is not None, "AMQP channel not started"
        return self._last_port

    @property
    def address(self) -> tuple[str, int]:
        return (self._host, self.port)

    def start(self) -> "AmqpChannelRuntime":
        self._running.set()
        listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listen.bind((self._host, self._requested_port))
        listen.listen(128)
        self._listen_socket = listen
        self._last_port = int(listen.getsockname()[1])
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="gsb-amqp-accept",
            daemon=True,
        )
        self._accept_thread.start()
        return self

    def stop(self) -> None:
        self._running.clear()
        listen = self._listen_socket
        self._listen_socket = None
        if listen is not None:
            try:
                listen.close()
            except OSError:
                pass
        with self._connections_lock:
            connections = list(self._connections)
            self._connections.clear()
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=5)

    def _accept_loop(self) -> None:
        assert self._listen_socket is not None
        while self._running.is_set():
            try:
                conn, _addr = self._listen_socket.accept()
            except OSError:
                return
            with self._connections_lock:
                self._connections.add(conn)
            thread = threading.Thread(
                target=self._serve_connection,
                args=(conn,),
                name="gsb-amqp-link",
                daemon=True,
            )
            thread.start()

    def _serve_connection(self, conn: socket.socket) -> None:
        try:
            while self._running.is_set():
                try:
                    wire = read_frame(conn)
                except (ConnectionError, OSError, json.JSONDecodeError):
                    return
                message = decode_amqp_wire(wire)
                markers = {
                    key: str(value)
                    for key, value in message.application_properties.items()
                    if not key.startswith("cloudEvents_")
                    and not key.startswith("cloudEvents:")
                }
                self._system.submit("amqp", message, markers)
                try:
                    write_frame(conn, {"ok": True, "received": True})
                except OSError:
                    return
        finally:
            with self._connections_lock:
                self._connections.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def handle_wire_for_test(self, wire: dict[str, Any]) -> dict[str, Any]:
        """Decode a wire frame exactly like the socket link and enqueue it."""

        message = decode_amqp_wire(wire)
        markers = {
            key: str(value)
            for key, value in message.application_properties.items()
            if not key.startswith("cloudEvents_") and not key.startswith("cloudEvents:")
        }
        self._system.submit("amqp", message, markers)
        return {"ok": True, "received": True}

    def __enter__(self) -> "AmqpChannelRuntime":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


class AmqpCloudProducer:
    """Encode a CloudEvent with the SDK AMQP binding and send one frame."""

    def __init__(self, runtime: AmqpChannelRuntime, timeout: float = 15.0) -> None:
        self._runtime = runtime
        self._timeout = timeout
        self._format = JSONFormat()

    def send(
        self,
        event: Any,
        *,
        transport_site: str | None = None,
        extra_properties: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        message = amqp_binding.to_binary(event, self._format)
        application_properties = dict(message.application_properties)
        if transport_site is not None:
            application_properties[TRANSPORT_SITE_PROPERTY] = transport_site
        if extra_properties:
            application_properties.update(extra_properties)
        outgoing = AMQPMessage(
            properties=dict(message.properties),
            application_properties=application_properties,
            application_data=message.application_data,
        )
        wire = encode_amqp_wire(outgoing)

        host, port = self._runtime.address
        try:
            with socket.create_connection((host, port), timeout=self._timeout) as conn:
                conn.settimeout(self._timeout)
                write_frame(conn, wire)
                ack = read_frame(conn)
            return {"ack": ack, "wire_bytes": len(json.dumps(wire).encode("utf-8"))}
        except (OSError, ConnectionError) as exc:
            raise ChannelUnavailable(f"AMQP channel unreachable: {exc}") from exc

    def send_spec(self, spec: Any) -> dict[str, Any]:
        return self.send(
            spec.event,
            transport_site=spec.transport_site,
            extra_properties=dict(spec.extra_markers) if spec.extra_markers else None,
        )
