"""
Wire boundary between real CloudEvents bindings and the migration ledger.

The ledger never trusts ``CloudEvent.get_time()`` for the business-time
evidence: the SDK injects ``now`` when ``time`` is absent.  Instead
:func:`extract_wire_time` reads the original time token straight from the
transport headers (HTTP ``ce-time`` / Kafka ``ce_time``) or the structured
JSON body before any SDK constructor runs.

Adapters accept the actual binding message types shipped with this SDK
(``cloudevents.core.bindings.http.HTTPMessage`` /
``cloudevents.core.bindings.kafka.KafkaMessage`` and the public
``cloudevents.v1.http`` / ``cloudevents.v1.kafka`` shapes), so the migration
drill exercises the real HTTP and Kafka code paths rather than a mock.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import unquote

from cloudevents.core.base import BaseCloudEvent
from cloudevents.core.bindings import http as core_http
from cloudevents.core.bindings import kafka as core_kafka
from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v03.event import CloudEvent as CloudEventV03
from cloudevents.migration.time_evidence import (
    BINDING_HTTP,
    BINDING_KAFKA,
    MODE_BINARY,
    MODE_STRUCTURED,
    SPECVERSION_V03,
    WireTime,
    parse_time_token,
)


@dataclass(frozen=True)
class WireMessage:
    """
    Transport-neutral CloudEvent message.

    ``headers`` always maps decoded header names to string values; Kafka
    byte headers are decoded as UTF-8 by the adapters.  ``body`` is the raw
    payload bytes (structured CloudEvent JSON or binary data).
    """

    binding: str
    headers: dict[str, str]
    body: bytes
    mode: str | None = None
    key: str | bytes | None = None

    def __post_init__(self) -> None:
        if isinstance(self.body, str):
            object.__setattr__(self, "body", self.body.encode("utf-8"))
        if self.mode is None:
            object.__setattr__(self, "mode", detect_mode(self.headers))

    def normalized_headers(self) -> dict[str, str]:
        return {str(name).lower(): str(value) for name, value in self.headers.items()}

    def header_value(self, attr_name: str) -> str | None:
        """Return the value of a CloudEvent attribute carried as a header."""
        wanted = attr_name.lower()
        for name, value in self.normalized_headers().items():
            if name == f"ce-{wanted}" or name == f"ce_{wanted}":
                return value
        return None

    def fingerprint(self) -> str:
        """
        Stable identity of one exact delivery.

        Two redeliveries of the same wire bytes share a fingerprint; a
        different binding representation (different headers/encoding) yields
        a different observation even when the event identity is identical.
        """
        import hashlib

        key = self.key
        if isinstance(key, bytes):
            key_repr: str | None = key.decode("utf-8", errors="surrogateescape")
        elif key is not None:
            key_repr = str(key)
        else:
            key_repr = None
        canonical = json.dumps(
            {
                "binding": self.binding,
                "headers": sorted(self.normalized_headers().items()),
                "body": self.body.decode("utf-8", errors="surrogateescape"),
                "key": key_repr,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8", errors="surrogateescape")
        return hashlib.sha256(canonical).hexdigest()


def detect_mode(headers: Mapping[str, str]) -> str:
    """Detect binary vs structured mode the same way the core bindings do."""
    for name in headers:
        lowered = str(name).lower()
        if lowered.startswith("ce-") or lowered.startswith("ce_"):
            return MODE_BINARY
    return MODE_STRUCTURED


def extract_time_token(wire: WireMessage) -> WireTime:
    """
    Extract the original ``time`` token without SDK defaulting.

    Binary mode reads the ``ce-time`` / ``ce_time`` header and applies the
    same percent-decoding as the HTTP binding.  Structured mode reads the
    ``time`` member of the JSON envelope.  Absent or null time yields an
    empty :class:`WireTime` (the pending-evidence case).
    """
    if wire.mode == MODE_BINARY:
        raw_header = wire.header_value("time")
        if raw_header is None:
            return parse_time_token(None)
        return parse_time_token(unquote(raw_header))

    raw_time: Any = None
    try:
        envelope = json.loads(wire.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        envelope = None
    if isinstance(envelope, Mapping):
        raw_time = envelope.get("time")
    if raw_time is None:
        return parse_time_token(None)
    if not isinstance(raw_time, str):
        # Defensive: non-string time is invalid per spec; let the SDK raise
        # during decoding, but keep the raw representation for evidence.
        raw_time = json.dumps(raw_time)
    return parse_time_token(raw_time)


def extract_identity(wire: WireMessage) -> tuple[str, str, str]:
    """
    Independently read ``(source, id, specversion)`` from the raw wire.

    Used by the independent replay oracle so identity extraction does not
    go through the gateway/SDK object model.
    """
    if wire.mode == MODE_BINARY:
        source = wire.header_value("source")
        event_id = wire.header_value("id")
        specversion = wire.header_value("specversion") or "1.0"
        return source or "", event_id or "", specversion
    try:
        envelope = json.loads(wire.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        envelope = {}
    if not isinstance(envelope, Mapping):
        return "", "", "1.0"
    return (
        str(envelope.get("source", "")),
        str(envelope.get("id", "")),
        str(envelope.get("specversion", "1.0")),
    )


def decode_event(wire: WireMessage) -> BaseCloudEvent:
    """Decode the wire through the real core HTTP/Kafka binding."""
    event_format = JSONFormat()
    if wire.binding == BINDING_KAFKA:
        headers = {
            name: (value.encode("utf-8") if isinstance(value, str) else bytes(value))
            for name, value in wire.headers.items()
        }
        message_key = wire.key
        if isinstance(message_key, str):
            message_key = message_key.encode("utf-8")
        kafka_message = core_kafka.KafkaMessage(
            headers=headers,
            key=message_key if message_key is not None else None,
            value=wire.body,
        )
        return core_kafka.from_kafka(kafka_message, event_format)
    http_message = core_http.HTTPMessage(headers=dict(wire.headers), body=wire.body)
    return core_http.from_http(http_message, event_format)


def decode_preserving(wire: WireMessage) -> tuple[BaseCloudEvent, WireTime]:
    """
    Decode via the real binding while keeping the raw time evidence truthful.

    Returns the SDK event and the :class:`WireTime` extracted from the raw
    transport.  When the wire had no time, the SDK-injected ``now`` default
    is removed from the constructed attributes so the returned event (and
    any re-serialization of it) faithfully represents the historical
    message instead of the decode instant.
    """
    wire_time = extract_time_token(wire)
    event = decode_event(wire)
    if not wire_time.has_time:
        attributes = getattr(event, "_attributes", None)
        if isinstance(attributes, dict):
            attributes.pop("time", None)
    return event, wire_time


def canonical_event_json(event: BaseCloudEvent) -> str:
    """Deterministic complete-event projection produced by the SDK format."""
    return JSONFormat().write(event).decode("utf-8")


def project_v03_json(event: BaseCloudEvent, wire_time: WireTime) -> str:
    """
    Project a decoded event into the original v0.3 wire format consumed by
    the old entry.

    Events already at v0.3 are re-serialized with their original fields
    (``schemaurl``, ``datacontentencoding``).  v1 events are renamed back
    (``dataschema`` -> ``schemaurl``) and stamped ``specversion=0.3``.
    Missing business time stays absent: the old entry must not book pending
    historical arrivals on the processing date.
    """
    attributes = dict(event.get_attributes())
    data = event.get_data()
    specversion = str(attributes.get("specversion", "1.0"))

    if specversion == SPECVERSION_V03 and isinstance(event, CloudEventV03):
        v03_event = event
        if not wire_time.has_time:
            v03_event._attributes.pop("time", None)
    else:
        if "dataschema" in attributes:
            attributes["schemaurl"] = attributes.pop("dataschema")
        else:
            attributes.pop("dataschema", None)
        attributes["specversion"] = SPECVERSION_V03
        if not wire_time.has_time:
            attributes.pop("time", None)
        v03_event = CloudEventV03(attributes=attributes, data=data)
        if not wire_time.has_time:
            v03_event._attributes.pop("time", None)

    return JSONFormat().write(v03_event).decode("utf-8")


def from_core_http(message: core_http.HTTPMessage) -> WireMessage:
    """Adapt the SDK core ``HTTPMessage`` to a :class:`WireMessage`."""
    headers = {str(name): str(value) for name, value in message.headers.items()}
    return WireMessage(
        binding=BINDING_HTTP,
        headers=headers,
        body=bytes(message.body),
        mode=detect_mode(headers),
    )


def from_core_kafka(message: core_kafka.KafkaMessage) -> WireMessage:
    """Adapt the SDK core ``KafkaMessage`` to a :class:`WireMessage`."""
    headers: dict[str, str] = {}
    for name, value in message.headers.items():
        if isinstance(value, (bytes, bytearray)):
            headers[str(name)] = bytes(value).decode("utf-8", errors="replace")
        else:
            headers[str(name)] = str(value)
    body = message.value
    if isinstance(body, str):
        body = body.encode("utf-8")
    return WireMessage(
        binding=BINDING_KAFKA,
        headers=headers,
        body=bytes(body),
        mode=detect_mode(headers),
        key=message.key,
    )


def from_public_http(
    headers: Mapping[str, str],
    data: str | bytes | None,
) -> WireMessage:
    """Adapt the public ``cloudevents.v1.http`` request shape."""
    body = (
        b""
        if data is None
        else data
        if isinstance(data, bytes)
        else data.encode("utf-8")
    )
    header_map = {str(name): str(value) for name, value in headers.items()}
    return WireMessage(
        binding=BINDING_HTTP,
        headers=header_map,
        body=body,
        mode=detect_mode(header_map),
    )


def from_public_kafka(message: Any) -> WireMessage:
    """
    Adapt the public ``cloudevents.v1.kafka.KafkaMessage`` NamedTuple.

    Duck-typed so callers may pass any object with ``headers`` (mapping of
    ``str -> bytes``), ``key`` and ``value`` attributes.
    """
    raw_headers = getattr(message, "headers")
    headers: dict[str, str] = {}
    for name, value in raw_headers.items():
        if isinstance(value, (bytes, bytearray)):
            headers[str(name)] = bytes(value).decode("utf-8", errors="replace")
        else:
            headers[str(name)] = str(value)
    value = getattr(message, "value", b"")
    if isinstance(value, str):
        value = value.encode("utf-8")
    return WireMessage(
        binding=BINDING_KAFKA,
        headers=headers,
        body=bytes(value or b""),
        mode=detect_mode(headers),
        key=getattr(message, "key", None),
    )
