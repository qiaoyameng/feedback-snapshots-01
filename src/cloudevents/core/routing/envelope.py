"""Envelope extraction for the alert router.

The router works on the same message types as the protocol bindings
(:class:`~cloudevents.core.bindings.kafka.KafkaMessage` and
:class:`~cloudevents.core.bindings.http.HTTPMessage`).

* Binary deliveries carry the envelope entirely in headers, so extraction is
  exact, cheap and *trusted*: no part of the message value is read.
* Structured deliveries carry the envelope in the JSON body.  The top level is
  scanned so that the payload can be skipped; values that would require
  materializing the payload are never built during extraction.

Extraction mirrors the per-binding ``from_binary`` / ``from_structured``
helpers: header prefixes, content-type mapping, ``time`` parsing,
``partitionkey`` handling and JSON ``null`` filtering are identical, so a
router decision is comparable with a full read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final

from dateutil.parser import isoparse

from cloudevents.core.bindings import kafka
from cloudevents.core.bindings.common import (
    CONTENT_TYPE_HEADER,
    DATACONTENTTYPE_ATTR,
    TIME_ATTR,
)
from cloudevents.core.routing.json_scan import scan_top_level

# Attributes that make up the CloudEvent envelope.  Anything else at the top of
# a structured body is payload-adjacent extension data.
ENVELOPE_ATTRIBUTES: Final[tuple[str, ...]] = (
    "specversion",
    "id",
    "source",
    "type",
    "datacontenttype",
    "dataschema",
    "subject",
    "time",
)


class EnvelopeError(ValueError):
    """Raised when an envelope cannot be extracted from a message."""


@dataclass(frozen=True)
class Envelope:
    """A view of a CloudEvent envelope.

    ``attributes`` maps CloudEvent attribute names to decoded values.
    ``body_attributes`` holds values found in a structured payload document.
    ``wrapper_attributes`` holds values asserted by the transport layer (for
    example HTTP headers alongside a structured body).  ``trusted`` means the
    attributes came from the transport rather than from the message body.
    """

    attributes: dict[str, Any]
    trusted: bool
    transport: str
    wrapper_attributes: dict[str, Any] = field(default_factory=dict)
    payload_available: bool = False
    duplicate_keys: tuple[str, ...] = ()
    # The top-level scan produced while extracting the envelope (structured
    # transports only) so later validation can reuse it.
    scan: dict[str, Any] | None = None

    def copy_attributes(self) -> dict[str, Any]:
        return dict(self.attributes)


def _decode_kafka_header(attr_name: str, raw: bytes) -> Any:
    value = raw.decode("utf-8")
    if attr_name == TIME_ATTR:
        return isoparse(value)
    return value


def envelope_from_kafka(message: kafka.KafkaMessage) -> Envelope:
    """Extract a trusted Kafka binary envelope without touching the value."""
    attributes: dict[str, Any] = {}
    for header_name, header_value in message.headers.items():
        normalized = header_name.lower()
        if normalized.startswith(kafka.CE_PREFIX):
            attr_name = normalized[len(kafka.CE_PREFIX) :]
            attributes[attr_name] = _decode_kafka_header(attr_name, header_value)
        elif normalized == CONTENT_TYPE_HEADER:
            attributes[DATACONTENTTYPE_ATTR] = header_value.decode("utf-8")

    if message.key is not None:
        attributes[kafka.PARTITIONKEY_ATTR] = (
            message.key.decode("utf-8")
            if isinstance(message.key, bytes)
            else message.key
        )

    attributes.setdefault("specversion", "1.0")
    return Envelope(
        attributes=attributes,
        trusted=True,
        transport="kafka-binary",
        payload_available=bool(message.value),
    )


def envelope_from_structured(
    body: bytes | bytearray | memoryview | str,
    *,
    transport: str,
    message_key: str | bytes | None = None,
    key_attribute: str | None = None,
    wrapper_attributes: dict[str, Any] | None = None,
) -> Envelope:
    """Extract a structured envelope while skipping the payload value."""
    try:
        scan = scan_top_level(
            body,
            eager_keys=ENVELOPE_ATTRIBUTES,
            skip_payload=True,
        )
    except ValueError as exc:
        raise EnvelopeError(str(exc)) from exc

    if not scan["is_object"]:
        raise EnvelopeError("structured CloudEvent must be a JSON object")

    attributes: dict[str, Any] = {}
    for key, (_, value) in scan["members"].items():
        if value is not None:
            attributes[key] = value

    attributes.setdefault("specversion", "1.0")

    time_value = attributes.get(TIME_ATTR)
    if isinstance(time_value, str):
        try:
            attributes[TIME_ATTR] = isoparse(time_value)
        except ValueError as exc:
            raise EnvelopeError(f"invalid 'time' attribute: {exc}") from exc

    if message_key is not None and key_attribute is not None:
        attributes[key_attribute] = (
            message_key.decode("utf-8")
            if isinstance(message_key, bytes)
            else message_key
        )

    return Envelope(
        attributes=attributes,
        trusted=False,
        transport=transport,
        wrapper_attributes=dict(wrapper_attributes or {}),
        payload_available=bool(body),
        duplicate_keys=tuple(scan["duplicate_keys"]),
        scan=scan,
    )


def envelope_from_http(
    message: Any,
    *,
    wrapper_attributes: dict[str, Any] | None = None,
) -> Envelope:
    return envelope_from_structured(
        message.body,
        transport="http-structured",
        wrapper_attributes=wrapper_attributes,
    )


def envelope_from_kafka_structured(
    message: kafka.KafkaMessage,
    *,
    wrapper_attributes: dict[str, Any] | None = None,
) -> Envelope:
    return envelope_from_structured(
        message.value,
        transport="kafka-structured",
        message_key=message.key,
        key_attribute=kafka.PARTITIONKEY_ATTR,
        wrapper_attributes=wrapper_attributes,
    )


def header_claims(headers: dict[str, Any], prefix: str) -> dict[str, Any]:
    """Collect CloudEvent attribute claims from transport headers.

    These are the "same-named fields" an outer layer may assert alongside a
    structured body.  All ``ce-`` prefixed header values are kept, since
    extensions (for example a severity assertion) are meaningful claims too.
    """
    claims: dict[str, Any] = {}
    for name, value in headers.items():
        normalized = name.lower()
        if normalized.startswith(prefix):
            attr_name = normalized[len(prefix) :]
            decoded = value.decode("utf-8") if isinstance(value, bytes) else str(value)
            if attr_name == TIME_ATTR:
                try:
                    decoded = isoparse(decoded)
                except ValueError as exc:
                    raise EnvelopeError(f"invalid 'time' header: {exc}") from exc
            claims[attr_name] = decoded
        elif normalized == CONTENT_TYPE_HEADER:
            claims[DATACONTENTTYPE_ATTR] = (
                value.decode("utf-8") if isinstance(value, bytes) else str(value)
            )
    return claims
