"""Payload selection parity with the SDK's JSONFormat.read."""

from __future__ import annotations

import base64
import json

import pytest

from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.routing.envelope import EnvelopeError
from cloudevents.core.routing.payload import read_payload, scan_payload


def _sdk_data(document: dict) -> object:
    body = json.dumps(document).encode()
    return JSONFormat().read(None, body).get_data()


@pytest.mark.parametrize(
    "document",
    [
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": {"score": 1}},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": "plain"},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": None, "data_base64": "aGVsbG8="},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data_base64": "aGVsbG8="},
        {"specversion": "0.3", "id": "1", "source": "/s", "type": "t", "datacontentencoding": "base64", "data": "aGVsbG8="},
        {"specversion": "0.3", "id": "1", "source": "/s", "type": "t", "data": {"a": 1}},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t"},
    ],
)
def test_read_payload_matches_sdk(document: dict) -> None:
    assert read_payload(json.dumps(document).encode()) == _sdk_data(document)


@pytest.mark.parametrize(
    "document",
    [
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": {"score": 1}},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": "plain"},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": None, "data_base64": "aGVsbG8="},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data_base64": "aGVsbG8="},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": {"a": 1}, "data_base64": "aGVsbG8="},
        {"specversion": "0.3", "id": "1", "source": "/s", "type": "t", "datacontentencoding": "base64", "data": "aGVsbG8="},
        {"specversion": "1.0"},
    ],
)
def test_scan_payload_accepts_valid_documents(document: dict) -> None:
    scan_payload(json.dumps(document).encode())


@pytest.mark.parametrize(
    "document",
    [
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data_base64": "!!bad!!"},
        {"specversion": "1.0", "id": "1", "source": "/s", "type": "t", "data": None, "data_base64": "!!bad!!"},
        {"specversion": "0.3", "id": "1", "source": "/s", "type": "t", "datacontentencoding": "base64", "data": "!!bad!!"},
    ],
)
def test_scan_payload_rejects_bad_base64(document: dict) -> None:
    with pytest.raises(EnvelopeError):
        scan_payload(json.dumps(document).encode())


def test_scan_ignores_data_base64_when_data_present() -> None:
    # ``data`` wins, so a bad ``data_base64`` does not affect the selected
    # payload for scanning purposes.
    document = {
        "specversion": "1.0",
        "id": "1",
        "source": "/s",
        "type": "t",
        "data": {"a": 1},
        "data_base64": "!!bad!!",
    }
    scan_payload(json.dumps(document).encode())
    assert read_payload(json.dumps(document).encode()) == {"a": 1}


def test_read_payload_rejects_non_object_and_bad_json() -> None:
    with pytest.raises(EnvelopeError):
        read_payload(b"[]")
    with pytest.raises(EnvelopeError):
        read_payload(b'{"specversion":"1.0"')
