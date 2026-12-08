"""Length-prefixed JSON framing used by the AMQP loopback transport.

The frame carries the SDK AMQP binding's ``AMQPMessage`` sections
(properties, application properties, application data).  The CloudEvents
attribute mapping itself is performed by ``cloudevents.core.bindings.amqp``;
this framing is only the socket carrier between the producer and the
channel ingress (the same role a real AMQP 1.0 connection/library plays).
"""

from __future__ import annotations

import json
import socket
from typing import Any

MAX_FRAME_BYTES = 64 * 1024 * 1024


class FrameError(RuntimeError):
    pass


def write_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(data) > MAX_FRAME_BYTES:
        raise FrameError(f"frame too large: {len(data)} bytes")
    sock.sendall(len(data).to_bytes(4, byteorder="big", signed=False) + data)


def _read_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise ConnectionError("socket closed before frame complete")
        chunks.extend(chunk)
    return bytes(chunks)


def read_frame(sock: socket.socket) -> dict[str, Any]:
    header = _read_exact(sock, 4)
    length = int.from_bytes(header, byteorder="big", signed=False)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise FrameError(f"invalid frame length: {length}")
    body = _read_exact(sock, length)
    return json.loads(body.decode("utf-8"))
