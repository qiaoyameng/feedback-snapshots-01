"""Unit tests for the non-materializing JSON scanner."""

from __future__ import annotations

import json

import pytest

from cloudevents.core.routing.json_scan import (
    JSONScanError,
    base64_payload_is_valid,
    scan_top_level,
    validate_document,
)


@pytest.mark.parametrize(
    "document",
    [
        "{}",
        "[]",
        "null",
        "true",
        "-0",
        "1e10",
        '""',
        '{"a": [1, {"b": null}], "c": "x"}',
        "  \n\t {\"a\":1} \r\n ",
        '{"a":"\\u00e9\\n\\t\\/"}',
    ],
)
def test_validate_document_accepts_valid(document: str) -> None:
    validate_document(document)


@pytest.mark.parametrize(
    "document",
    [
        "",
        "   ",
        "{",
        "[1,]",
        '{"a":1,}',
        '{"a"}',
        '{"a":}',
        '"unterminated',
        "1 2",
        "01",
        "+1",
        '{"a": "\\q"}',
        '{"a": "\x01"}',
        "nul",
    ],
)
def test_validate_document_rejects_invalid(document: str) -> None:
    with pytest.raises(JSONScanError):
        validate_document(document)


def test_validate_document_matches_stdlib_on_fuzz() -> None:
    samples = [
        '{"a":1,"b":[true,false,null,"\\ud800"]}',
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a":"\\ud83d\\ude00"}',
        "[{}, [], 0, -0.5, 1E+3]",
        '{"a":{"b":{"c":[1,2,3]}}}',
        "1.",
        "1e",
        "1 2",
        '{"a":1,}',
        "[1,]",
        '"unterminated',
        '{"a": "\\q"}',
        "01",
    ]
    for sample in samples:
        try:
            json.loads(sample)
            stdlib_ok = True
        except json.JSONDecodeError:
            stdlib_ok = False
        try:
            validate_document(sample)
            scan_ok = True
        except JSONScanError:
            scan_ok = False
        assert scan_ok is stdlib_ok, sample


def test_scan_top_level_skips_payload() -> None:
    body = b'{"id":"1","source":"/s","type":"t","specversion":"1.0","data":{"big":"' + b"x" * 100_000 + b'"}}'
    scan = scan_top_level(body)
    assert scan["is_object"]
    assert scan["members"]["id"] == ("value", "1")
    assert scan["members"]["data"] == (None, None)
    assert scan["payload"][0] == "data"
    assert scan["order"] == ["id", "source", "type", "specversion", "data"]


def test_scan_top_level_tracks_duplicate_keys() -> None:
    body = b'{"id":"1","id":"2","data":1}'
    scan = scan_top_level(body)
    assert "id" in scan["duplicate_keys"]
    assert scan["members"]["id"] == ("value", "2")


def test_scan_top_level_marks_nested_attributes_opaque() -> None:
    body = b'{"id":"1","source":"/s","type":"t","specversion":"1.0","metadata":{"k":"v"}}'
    scan = scan_top_level(body)
    assert scan["members"]["metadata"] == ("opaque", None)


@pytest.mark.parametrize(
    "value, valid",
    [
        ("", True),
        ("YQ==", True),
        ("YQ", False),
        ("====", True),
        ("A===", False),
        ("AAAA", True),
        ("!!", True),
        ("AAAA=", True),
        ("A=E?m", False),
        ("S=FlQ6Jz9Z9CjFTW-", False),
    ],
)
def test_base64_acceptance_matches_stdlib(value: str, valid: bool) -> None:
    import base64

    expected = True
    try:
        base64.b64decode(value)
    except Exception:  # noqa: BLE001
        expected = False
    assert base64_payload_is_valid(value) is expected
    assert valid == expected
