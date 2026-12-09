"""Non-materializing JSON scanning helpers used by the alert router.

The router has to make routing decisions for very large CloudEvent bodies.  For
structured documents the attributes live at the top level of the JSON object
while the payload lives under ``data`` / ``data_base64``.  Parsing the whole
document with :func:`json.loads` materializes the payload dict, which is both
slow and memory hungry for big alerts.

This module provides a small, strict scanner that:

* validates the complete document exactly like :func:`json.loads` does (same
  acceptance of ``NaN``/``Infinity``/lone surrogates, same rejection of
  trailing content, control characters and bad escapes),
* extracts the top-level members that are *not* the payload without building
  their Python values, and
* can skip (validate without materializing) the payload value.

Only the handful of top-level attributes are ever turned into Python objects,
and only when the caller asks for them.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any

class _ContainerMarker:
    """Marker for a payload member whose value is a JSON object/array."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<container>"


_CONTAINER = _ContainerMarker()

_WS = re.compile(r"[ \t\r\n]*")
_ESC_OR_CTRL = re.compile(r'[\x00-\x1f"\\]')
_HEX = re.compile(r"[0-9a-fA-F]{4}")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_LITERAL = re.compile(r"true|false|null|NaN|Infinity|-Infinity")

_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}

_B64_VALIDITY: dict[str, bool] = {}


class JSONScanError(ValueError):
    """Raised when a document is not valid JSON."""


def _decode_string(text: str, start: int) -> tuple[str, int]:
    """Decode a JSON string beginning at ``text[start] == '"'``.

    Mirrors the escape handling of CPython's JSON decoder, including lone
    surrogates (``"\\ud800"`` decodes to a string containing a lone surrogate).
    """
    n = len(text)
    i = start + 1
    parts: list[str] = []
    chunk_start = i
    while True:
        m = _ESC_OR_CTRL.search(text, i)
        if m is None:
            raise JSONScanError("unterminated string")
        j = m.start()
        c = text[j]
        if c == '"':
            parts.append(text[chunk_start:j])
            return "".join(parts), j + 1
        if c != "\\":
            raise JSONScanError("control character in string")
        parts.append(text[chunk_start:j])
        if j + 1 >= n:
            raise JSONScanError("unterminated escape")
        e = text[j + 1]
        if e in _SIMPLE_ESCAPES:
            parts.append(_SIMPLE_ESCAPES[e])
            i = j + 2
            chunk_start = i
            continue
        if e == "u":
            h = text[j + 2 : j + 6]
            if len(h) != 4 or _HEX.fullmatch(h) is None:
                raise JSONScanError("invalid unicode escape")
            hb = int(h, 16)
            if 0xD800 <= hb <= 0xDBFF:
                # CPython combines a high surrogate with a following low one,
                # but keeps it verbatim when it is not followed by one.
                nxt = text[j + 8 : j + 10]
                if text[j + 6 : j + 8] == "\\u" and nxt:
                    h2 = text[j + 8 : j + 12]
                    if len(h2) == 4 and _HEX.fullmatch(h2) is not None:
                        lb = int(h2, 16)
                        if 0xDC00 <= lb <= 0xDFFF:
                            parts.append(
                                chr(0x10000 + ((hb - 0xD800) << 10) + (lb - 0xDC00))
                            )
                            i = j + 12
                            chunk_start = i
                            continue
                parts.append(chr(hb))
                i = j + 6
                chunk_start = i
                continue
            parts.append(chr(hb))
            i = j + 6
            chunk_start = i
            continue
        raise JSONScanError("invalid escape")


def _skip_value(text: str, pos: int) -> int:
    """Validate one JSON value starting at ``pos`` and return its end index.

    Iterative, so arbitrarily deep bodies do not exhaust the Python stack.
    """
    n = len(text)
    # Sentinel frame so a scalar root terminates through the same code path.
    stack: list[str] = [""]
    expect_value = True
    while True:
        if expect_value:
            pos = _WS.match(text, pos).end()
            if pos >= n:
                raise JSONScanError("unexpected end of document")
            c = text[pos]
            if c == '"':
                _, pos = _decode_string(text, pos)
            elif c == "{":
                stack.append("}")
                pos += 1
                pos = _WS.match(text, pos).end()
                if text[pos : pos + 1] == "}":
                    pos += 1
                    stack.pop()
                    if len(stack) == 1:
                        return pos
                    expect_value = False
                    continue
                if pos >= n or text[pos] != '"':
                    raise JSONScanError("expected object key")
                _, pos = _decode_string(text, pos)
                pos = _WS.match(text, pos).end()
                if text[pos : pos + 1] != ":":
                    raise JSONScanError("expected ':'")
                pos += 1
                expect_value = True
                continue
            elif c == "[":
                stack.append("]")
                pos += 1
                pos = _WS.match(text, pos).end()
                if text[pos : pos + 1] == "]":
                    pos += 1
                    stack.pop()
                    if len(stack) == 1:
                        return pos
                    expect_value = False
                    continue
                expect_value = True
                continue
            elif c in "}]":
                raise JSONScanError("unexpected closing bracket")
            else:
                m = _NUMBER.match(text, pos)
                if m is None:
                    m = _LITERAL.match(text, pos)
                if m is None:
                    raise JSONScanError("unexpected token")
                pos = m.end()
            expect_value = False
            if len(stack) == 1:
                return pos
            continue
        pos = _WS.match(text, pos).end()
        if pos >= n:
            raise JSONScanError("unexpected end of document")
        ch = text[pos]
        top = stack[-1]
        if ch == ",":
            pos += 1
            pos = _WS.match(text, pos).end()
            if top == "}":
                if pos >= n or text[pos] != '"':
                    raise JSONScanError("expected object key")
                _, pos = _decode_string(text, pos)
                pos = _WS.match(text, pos).end()
                if text[pos : pos + 1] != ":":
                    raise JSONScanError("expected ':'")
                pos += 1
            expect_value = True
            continue
        if ch == top:
            pos += 1
            stack.pop()
            if len(stack) == 1:
                return pos
            continue
        raise JSONScanError("unexpected token in container")


def _decode_utf8(data: bytes | bytearray | memoryview) -> str:
    try:
        return bytes(data).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JSONScanError(str(exc)) from exc


def _scalar_value(text: str, start: int, end: int) -> Any:
    return json.loads(text[start:end])


def scan_top_level(
    data: str | bytes | bytearray | memoryview,
    *,
    payload_keys: tuple[str, ...] = ("data", "data_base64"),
    eager_keys: tuple[str, ...] = (),
    skip_payload: bool = True,
) -> dict[str, Any]:
    """Scan a top-level JSON object without materializing its payload.

    Returns a dict with:

    ``is_object``
        ``True`` when the document's root is a JSON object.
    ``members``
        A mapping of top-level member name to ``(kind, value)`` where ``kind``
        is ``"value"`` (decoded), ``None`` (payload not decoded, or value is
        JSON ``null``), or ``"opaque"`` (never requested).
    ``payload``
        ``(key, offset)`` for the payload member that was skipped, if any.
    ``order``
        Top-level member names in document order.
    ``duplicate_keys``
        Names that appeared more than once at the top level.
    """

    text = _decode_utf8(data) if isinstance(data, (bytes, bytearray, memoryview)) else data
    n = len(text)
    pos = _WS.match(text, 0).end()
    if pos >= n:
        raise JSONScanError("empty document")
    if text[pos] != "{":
        # Validate the document exactly, but there is no envelope to scan.
        end = _WS.match(text, _skip_value(text, pos)).end()
        if end != n:
            raise JSONScanError("trailing content")
        return {
            "is_object": False,
            "members": {},
            "payload": None,
            "payload_markers": {},
            "payload_present": frozenset(),
            "order": [],
            "duplicate_keys": [],
        }

    members: dict[str, tuple[str | None, Any]] = {}
    order: list[str] = []
    duplicates: list[str] = []
    payload: tuple[str, int] | None = None
    payload_markers: dict[str, Any] = {}
    payload_present: set[str] = set()

    pos = _WS.match(text, 1).end()
    if text[pos : pos + 1] == "}":
        pos += 1
    else:
        while True:
            pos = _WS.match(text, pos).end()
            if pos >= n or text[pos] != '"':
                raise JSONScanError("expected object key")
            key, pos = _decode_string(text, pos)
            pos = _WS.match(text, pos).end()
            if text[pos : pos + 1] != ":":
                raise JSONScanError("expected ':'")
            pos = _WS.match(text, pos + 1).end()
            if pos >= n:
                raise JSONScanError("unexpected end of document")

            value_start = pos
            if key in duplicates:
                is_duplicate = True
            else:
                is_duplicate = key in members
            if is_duplicate:
                duplicates.append(key)

            if key in eager_keys or key not in payload_keys:
                first = text[pos]
                if first == '"':
                    value, pos = _decode_string(text, pos)
                    members[key] = ("value", value)
                elif first in "{[":
                    pos = _skip_value(text, pos)
                    members[key] = ("opaque", None)
                else:
                    m = _NUMBER.match(text, pos)
                    if m is None:
                        m = _LITERAL.match(text, pos)
                    if m is None:
                        raise JSONScanError("unexpected token")
                    raw_end = m.end()
                    members[key] = (
                        "value",
                        _scalar_value(text, value_start, raw_end),
                    )
                    pos = raw_end
            elif skip_payload:
                payload_present.add(key)
                first = text[pos]
                if first == '"':
                    value, pos = _decode_string(text, pos)
                elif first in "{[":
                    pos = _skip_value(text, pos)
                    value = _CONTAINER
                else:
                    m = _NUMBER.match(text, pos)
                    if m is None:
                        m = _LITERAL.match(text, pos)
                    if m is None:
                        raise JSONScanError("unexpected token")
                    raw_end = m.end()
                    value = _scalar_value(text, value_start, raw_end)
                    pos = raw_end
                members[key] = (None, None)
                payload_markers.setdefault(key, value)
                if payload is None:
                    payload = (key, value_start)
            else:
                # Payload requested: decode it exactly like json.loads while
                # keeping it identified so callers can pick the right member.
                first = text[pos]
                if first == '"':
                    value, pos = _decode_string(text, pos)
                    members[key] = ("value", value)
                elif first in "{[":
                    end = _skip_value(text, pos)
                    members[key] = ("value", json.loads(text[value_start:end]))
                    pos = end
                else:
                    m = _NUMBER.match(text, pos)
                    if m is None:
                        m = _LITERAL.match(text, pos)
                    if m is None:
                        raise JSONScanError("unexpected token")
                    raw_end = m.end()
                    members[key] = (
                        "value",
                        _scalar_value(text, value_start, raw_end),
                    )
                    pos = raw_end
                if payload is None:
                    payload = (key, value_start)

            order.append(key)
            pos = _WS.match(text, pos).end()
            ch = text[pos : pos + 1]
            if ch == ",":
                pos += 1
                continue
            if ch == "}":
                pos += 1
                break
            raise JSONScanError("unexpected token in object")

    pos = _WS.match(text, pos).end()
    if pos != n:
        raise JSONScanError("trailing content")
    return {
        "is_object": True,
        "members": members,
        "payload": payload,
        "payload_markers": payload_markers,
        "payload_present": frozenset(payload_present),
        "order": order,
        "duplicate_keys": duplicates,
    }


def validate_document(data: str | bytes | bytearray | memoryview) -> None:
    """Validate a complete JSON document without materializing any value."""
    text = _decode_utf8(data) if isinstance(data, (bytes, bytearray, memoryview)) else data
    pos = _WS.match(text, 0).end()
    if pos >= len(text):
        raise JSONScanError("empty document")
    pos = _skip_value(text, pos)
    if _WS.match(text, pos).end() != len(text):
        raise JSONScanError("trailing content")


def base64_payload_is_valid(value: str) -> bool:
    """Return whether ``base64.b64decode(value)`` would succeed.

    Only the acceptance (not the decoded bytes) is needed, so the result is
    memoized per distinct payload string.  Validation itself delegates to the
    stdlib decoder to stay bit-for-bit compatible with full reads.
    """
    cached = _B64_VALIDITY.get(value)
    if cached is not None:
        return cached
    try:
        base64.b64decode(value)
    except (binascii.Error, ValueError):
        _B64_VALIDITY[value] = False
        return False
    _B64_VALIDITY[value] = True
    return True
