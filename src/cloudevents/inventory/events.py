#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""HTTP CloudEvent ingestion for inventory proofs.

Every inbound message — binary *or* structured content mode — is parsed and
validated through the real CloudEvents Python SDK
(:mod:`cloudevents.core.bindings.http`) before any payload field is trusted.
"""

from __future__ import annotations

from typing import Any, Mapping

from cloudevents.core.bindings.http import (
    CE_PREFIX,
    HTTPMessage,
    from_binary_event,
    from_http_event,
    from_structured_event,
)
from cloudevents.core.formats.json import JSONFormat

from .errors import InvalidEventError
from .model import (
    DeltaOp,
    EventType,
    InventoryItem,
    MessageMode,
    ReceivedEvent,
    ScopeKey,
    canonical_receipt_hash,
)

_JSON_FORMAT = JSONFormat()


def detect_mode(headers: Mapping[str, str]) -> MessageMode:
    """Determine the HTTP content mode from request headers.

    Presence of any ``ce-`` prefixed header means binary content mode;
    otherwise the event envelope is expected in the structured body.
    """
    if any(key.lower().startswith(CE_PREFIX) for key in headers):
        return MessageMode.BINARY
    return MessageMode.STRUCTURED


def _sdk_parse(headers: Mapping[str, str], body: bytes, mode: MessageMode) -> Any:
    """Parse the message through the SDK binding for the detected content mode.

    The SDK enforces CloudEvents required attributes, type rules and JSON
    (de)serialization. Required binary-mode attributes are checked explicitly
    because the SDK defaults a missing ``ce-specversion`` to 1.0 instead of
    rejecting the message. A final auto-detecting SDK parse is used as a
    cross-check that both modes produce an equivalent event.
    """
    if mode is MessageMode.BINARY:
        lower = {key.lower() for key in headers}
        for required in ("ce-id", "ce-source", "ce-type", "ce-specversion"):
            if required not in lower:
                raise InvalidEventError(
                    f"binary CloudEvent is missing required header '{required}'"
                )

    message = HTTPMessage(headers=dict(headers), body=body)
    try:
        if mode is MessageMode.BINARY:
            event = from_binary_event(message, _JSON_FORMAT)
        else:
            event = from_structured_event(message, _JSON_FORMAT)
        cross_check = from_http_event(message, _JSON_FORMAT)
    except Exception as exc:  # SDK validation failures surface as InvalidEventError
        raise InvalidEventError(f"SDK rejected the HTTP CloudEvent: {exc}") from exc

    if (
        event.get_id() != cross_check.get_id()
        or event.get_type() != cross_check.get_type()
    ):
        raise InvalidEventError(
            "binary/structured SDK parsers disagree on the event identity"
        )
    return event


def _require(data: Any, key: str, expected_type: type | tuple[type, ...]) -> Any:
    if not isinstance(data, dict):
        raise InvalidEventError("event data must be a JSON object")
    value = data.get(key)
    if not isinstance(value, expected_type) or (
        isinstance(value, bool) and expected_type in (int, (int,))
    ):
        raise InvalidEventError(
            f"data field '{key}' must be of type {expected_type}, "
            f"got {type(value).__name__}"
        )
    return value


def _parse_scope(data: dict[str, Any]) -> ScopeKey:
    warehouse = _require(data, "warehouse", str)
    category = _require(data, "category", str)
    if not warehouse or not category:
        raise InvalidEventError("'warehouse' and 'category' must be non-empty strings")
    return ScopeKey(warehouse=warehouse, category=category)


def _parse_sequence(data: dict[str, Any]) -> int:
    sequence = _require(data, "sequence", int)
    if sequence < 0:
        raise InvalidEventError("'sequence' must be non-negative")
    return sequence


def _parse_items(raw_items: Any) -> list[InventoryItem]:
    if not isinstance(raw_items, list) or not raw_items:
        raise InvalidEventError("'items' must be a non-empty list")
    items: list[InventoryItem] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            raise InvalidEventError("each item must be an object")
        sku = raw.get("sku")
        quantity = raw.get("quantity")
        if not isinstance(sku, str) or not sku:
            raise InvalidEventError("item 'sku' must be a non-empty string")
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
            raise InvalidEventError("item 'quantity' must be a non-negative integer")
        if sku in seen:
            raise InvalidEventError(f"duplicate sku '{sku}' within one event")
        seen.add(sku)
        items.append(InventoryItem(sku=sku, quantity=quantity))
    return items


def _validate_payload(event_type: EventType, data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise InvalidEventError("event data must be a JSON object")

    if event_type is EventType.DELTA:
        raw_ops = data.get("ops")
        if not isinstance(raw_ops, list) or not raw_ops:
            raise InvalidEventError("delta 'ops' must be a non-empty list")
        seen: set[str] = set()
        for raw in raw_ops:
            if not isinstance(raw, dict):
                raise InvalidEventError("each delta op must be an object")
            op_value = raw.get("op")
            try:
                op = DeltaOp(op_value)
            except ValueError:
                raise InvalidEventError(
                    f"unknown delta op '{op_value}', expected one of "
                    f"{[member.value for member in DeltaOp]}"
                ) from None
            sku = raw.get("sku")
            if not isinstance(sku, str) or not sku:
                raise InvalidEventError("delta op 'sku' must be a non-empty string")
            if sku in seen:
                raise InvalidEventError(f"duplicate delta op for sku '{sku}'")
            seen.add(sku)
            quantity = raw.get("quantity")
            if op is DeltaOp.UPSERT:
                if not isinstance(quantity, int) or isinstance(quantity, bool):
                    raise InvalidEventError("upsert requires an integer 'quantity'")
                if quantity < 0:
                    raise InvalidEventError("upsert quantity must be non-negative")
            elif quantity is not None:
                raise InvalidEventError("delete op must not carry a quantity")
        return data

    page_count = _require(data, "page_count", int)
    if page_count < 1:
        raise InvalidEventError("'page_count' must be >= 1")

    if event_type is EventType.PAGE:
        page = _require(data, "page", int)
        if not 1 <= page <= page_count:
            raise InvalidEventError("'page' must be between 1 and 'page_count'")
        _parse_items(data.get("items"))
    return data


def parse_http_event(headers: Mapping[str, str], body: bytes) -> ReceivedEvent:
    """Validate an inbound HTTP CloudEvent and return a typed proof.

    Supports both binary and structured content modes, each verified through
    the CloudEvents SDK.
    """
    if isinstance(body, str):
        body = body.encode("utf-8")
    if not isinstance(body, (bytes, bytearray)):
        raise InvalidEventError("HTTP body must be bytes")
    body = bytes(body)

    mode = detect_mode(headers)
    event = _sdk_parse(headers, body, mode)

    try:
        event_type = EventType(event.get_type())
    except ValueError:
        raise InvalidEventError(
            f"unsupported event type '{event.get_type()}', expected one of "
            f"{[member.value for member in EventType]}"
        ) from None

    if event.get_specversion() != "1.0":
        raise InvalidEventError(
            f"only specversion 1.0 is supported, got {event.get_specversion()}"
        )

    data = event.get_data()
    _validate_payload(event_type, data)
    scope = _parse_scope(data)
    sequence = _parse_sequence(data)

    receipt_hash = canonical_receipt_hash(
        event_id=event.get_id(),
        source=event.get_source(),
        event_type=event_type.value,
        specversion=event.get_specversion(),
        data=data,
    )

    return ReceivedEvent(
        event_id=event.get_id(),
        source=event.get_source(),
        event_type=event_type,
        scope=scope,
        sequence=sequence,
        data=data,
        mode=mode,
        receipt_hash=receipt_hash,
        raw_headers={key: str(value) for key, value in headers.items()},
        raw_body=body,
    )
