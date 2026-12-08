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

"""SDK-backed validation of binary and structured HTTP CloudEvents."""

from __future__ import annotations

import pytest

from cloudevents.inventory import (
    EventType,
    InvalidEventError,
    MessageMode,
    build_binary_message,
    build_message,
    build_structured_message,
    parse_http_event,
)

from .conftest import AUTHORIZED_SOURCE, WAREHOUSE


def _manifest() -> dict[str, object]:
    return {
        "warehouse": WAREHOUSE,
        "category": "CAT-A",
        "sequence": 1,
        "page_count": 1,
    }


def test_binary_message_round_trips_through_sdk() -> None:
    message = build_binary_message(
        "evt-binary", AUTHORIZED_SOURCE, EventType.MANIFEST.value, _manifest()
    )
    assert message.mode is MessageMode.BINARY
    assert any(key.lower().startswith("ce-") for key in message.headers)
    assert message.headers["ce-specversion"] == "1.0"

    received = parse_http_event(message.headers, message.body)
    assert received.event_type is EventType.MANIFEST
    assert received.mode is MessageMode.BINARY
    assert received.scope.warehouse == WAREHOUSE
    assert received.sequence == 1


def test_structured_message_round_trips_through_sdk() -> None:
    message = build_structured_message(
        "evt-structured", AUTHORIZED_SOURCE, EventType.MANIFEST.value, _manifest()
    )
    assert message.mode is MessageMode.STRUCTURED
    assert message.headers["content-type"] == "application/cloudevents+json"
    assert (
        b'"specversion": "1.0"' in message.body
        or b'"specversion":"1.0"' in message.body
    )

    received = parse_http_event(message.headers, message.body)
    assert received.event_type is EventType.MANIFEST
    assert received.mode is MessageMode.STRUCTURED


def test_both_modes_of_same_event_share_receipt_hash() -> None:
    data = _manifest()
    binary = build_message(
        MessageMode.BINARY, "evt-same", AUTHORIZED_SOURCE,
        EventType.MANIFEST.value, data,
    )
    structured = build_message(
        MessageMode.STRUCTURED, "evt-same", AUTHORIZED_SOURCE,
        EventType.MANIFEST.value, data,
    )
    left = parse_http_event(binary.headers, binary.body)
    right = parse_http_event(structured.headers, structured.body)
    assert left.receipt_hash == right.receipt_hash


def test_page_and_delta_types_are_accepted() -> None:
    page = build_message(
        MessageMode.BINARY,
        "evt-page",
        AUTHORIZED_SOURCE,
        EventType.PAGE.value,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 2,
            "manifest_id": "evt-manifest",
            "page": 1,
            "page_count": 1,
            "items": [{"sku": "sku-1", "quantity": 7}],
        },
    )
    received_page = parse_http_event(page.headers, page.body)
    assert received_page.event_type is EventType.PAGE

    delta = build_message(
        MessageMode.STRUCTURED,
        "evt-delta",
        AUTHORIZED_SOURCE,
        EventType.DELTA.value,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 3,
            "ops": [
                {"op": "upsert", "sku": "sku-1", "quantity": 9},
                {"op": "delete", "sku": "sku-2"},
            ],
        },
    )
    received_delta = parse_http_event(delta.headers, delta.body)
    assert received_delta.event_type is EventType.DELTA
    assert received_delta.data["ops"][0]["op"] == "upsert"


def test_unknown_event_type_is_rejected() -> None:
    message = build_message(
        MessageMode.STRUCTURED,
        "evt-bad-type",
        AUTHORIZED_SOURCE,
        "com.example.inventory.unknown.v1",
        _manifest(),
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, message.body)


def test_malformed_structured_body_is_rejected() -> None:
    message = build_structured_message(
        "evt-tampered", AUTHORIZED_SOURCE, EventType.MANIFEST.value, _manifest()
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, b"{not-valid-json")


def test_binary_message_missing_specversion_is_rejected() -> None:
    message = build_binary_message(
        "evt-no-spec", AUTHORIZED_SOURCE, EventType.MANIFEST.value, _manifest()
    )
    headers = {key: value for key, value in message.headers.items()
               if key.lower() != "ce-specversion"}
    with pytest.raises(InvalidEventError):
        parse_http_event(headers, message.body)


def test_payload_with_missing_scope_is_rejected() -> None:
    message = build_message(
        MessageMode.STRUCTURED,
        "evt-no-scope",
        AUTHORIZED_SOURCE,
        EventType.MANIFEST.value,
        {"sequence": 1, "page_count": 1},
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, message.body)


def test_negative_quantity_is_rejected() -> None:
    message = build_message(
        MessageMode.BINARY,
        "evt-bad-qty",
        AUTHORIZED_SOURCE,
        EventType.PAGE.value,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 2,
            "manifest_id": "m",
            "page": 1,
            "page_count": 1,
            "items": [{"sku": "sku-1", "quantity": -1}],
        },
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, message.body)


def test_delta_with_unknown_op_is_rejected() -> None:
    message = build_message(
        MessageMode.STRUCTURED,
        "evt-bad-op",
        AUTHORIZED_SOURCE,
        EventType.DELTA.value,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 3,
            "ops": [{"op": "explode", "sku": "sku-1"}],
        },
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, message.body)


def test_delete_op_with_quantity_is_rejected() -> None:
    message = build_message(
        MessageMode.STRUCTURED,
        "evt-delete-qty",
        AUTHORIZED_SOURCE,
        EventType.DELTA.value,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 3,
            "ops": [{"op": "delete", "sku": "sku-1", "quantity": 0}],
        },
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, message.body)


def test_page_outside_page_count_is_rejected() -> None:
    message = build_message(
        MessageMode.STRUCTURED,
        "evt-page-oob",
        AUTHORIZED_SOURCE,
        EventType.PAGE.value,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 2,
            "manifest_id": "m",
            "page": 3,
            "page_count": 2,
            "items": [{"sku": "sku-1", "quantity": 1}],
        },
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, message.body)


def test_duplicate_sku_in_one_event_is_rejected() -> None:
    message = build_message(
        MessageMode.STRUCTURED,
        "evt-dup-sku",
        AUTHORIZED_SOURCE,
        EventType.PAGE.value,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 2,
            "manifest_id": "m",
            "page": 1,
            "page_count": 1,
            "items": [
                {"sku": "sku-1", "quantity": 1},
                {"sku": "sku-1", "quantity": 2},
            ],
        },
    )
    with pytest.raises(InvalidEventError):
        parse_http_event(message.headers, message.body)
