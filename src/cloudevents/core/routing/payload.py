"""Payload extraction for the alert router.

Selecting the event data must produce exactly what the SDK's
``JSONFormat.read`` produces, including ``data_base64`` decoding and v0.3
``datacontentencoding`` handling.

``read_payload`` is the full read used by the reference configuration.

``scan_payload`` is the lazy configuration: it validates the whole document and
the payload structure (including base64 decodability) without materializing the
payload value.  Both paths reject malformed bodies with ``EnvelopeError`` so
their outcomes are comparable.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Any

from cloudevents.core.routing.envelope import EnvelopeError
from cloudevents.core.routing.json_scan import (
    base64_payload_is_valid,
    scan_top_level,
    validate_document,
)

# Sentinel for a JSON ``null`` payload value (distinct from an absent member).
# The scanner stores Python ``None`` for a literal null and a marker object for
# containers, so a missing key is the only "absent" signal.
_NULL = None


@dataclass(frozen=True)
class PayloadScan:
    """Result of a non-materializing payload validation."""

    member: str


def _normalise_specversion(attributes: dict[str, Any]) -> str:
    value = attributes.get("specversion")
    return value if isinstance(value, str) else "1.0"


def read_payload(body: bytes | bytearray | memoryview | str) -> Any:
    """Read the event data exactly like ``JSONFormat.read`` does."""
    if isinstance(body, (bytes, bytearray, memoryview)):
        try:
            text = bytes(body).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EnvelopeError(str(exc)) from exc
    else:
        text = body
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise EnvelopeError(str(exc)) from exc
    if not isinstance(document, dict):
        raise EnvelopeError("structured CloudEvent must be a JSON object")

    attributes = {key: value for key, value in document.items() if value is not None}
    specversion = _normalise_specversion(attributes)

    if specversion == "0.3" and "datacontentencoding" in attributes:
        encoding = str(attributes.get("datacontentencoding", "")).lower()
        if encoding == "base64" and isinstance(attributes.get("data"), str):
            try:
                return base64.b64decode(attributes["data"])
            except (binascii.Error, ValueError) as exc:
                raise EnvelopeError(str(exc)) from exc

    data = attributes.get("data")
    if data is not None:
        return data

    data_base64 = attributes.get("data_base64")
    if data_base64 is not None:
        try:
            return base64.b64decode(data_base64)
        except (binascii.Error, TypeError, ValueError) as exc:
            raise EnvelopeError(str(exc)) from exc

    return None


def scan_payload(body: bytes | bytearray | memoryview | str) -> PayloadScan:
    """Validate a payload without materializing it."""
    validate_document(body)
    scan = scan_top_level(
        body,
        skip_payload=True,
        eager_keys=("specversion", "datacontentencoding"),
    )
    return payload_scan_from_result(scan)


def payload_scan_from_result(scan: dict[str, Any]) -> PayloadScan:
    """Apply payload selection/validation to an existing top-level scan."""
    if not scan["is_object"]:
        raise EnvelopeError("structured CloudEvent must be a JSON object")

    members = scan["members"]
    markers = scan["payload_markers"]
    present = scan["payload_present"]
    specversion = _normalise_specversion(
        {key: value for key, (kind, value) in members.items() if kind == "value"}
    )

    # ``data`` wins when present and its value is not JSON null.  A container
    # value is marked as present even though it is not materialized.
    data_marker = markers.get("data")
    data_present = "data" in present and data_marker is not _NULL
    if specversion == "0.3" and data_present:
        encoding_entry = members.get("datacontentencoding")
        if (
            encoding_entry is not None
            and encoding_entry[0] == "value"
            and isinstance(encoding_entry[1], str)
            and encoding_entry[1].lower() == "base64"
            and isinstance(data_marker, str)
        ):
            if not base64_payload_is_valid(data_marker):
                raise EnvelopeError("Invalid base64-encoded string")
            return PayloadScan("data")

    if data_present:
        return PayloadScan("data")

    b64_marker = markers.get("data_base64")
    if "data_base64" in present and b64_marker is not _NULL:
        if not isinstance(b64_marker, str) or not base64_payload_is_valid(b64_marker):
            raise EnvelopeError("Invalid base64-encoded string")
        return PayloadScan("data_base64")

    return PayloadScan("none")
