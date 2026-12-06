"""Classify a real ``feedparser.parse`` result.

The classifier is the analytical core of the incident response. It reads the
actual :class:`feedparser.FeedParserDict` produced by the real request and
parsing call path (``feedparser.parse`` -> ``feedparser.api._open_resource``
-> ``feedparser.http.get`` -> ``requests.get``, then the SAX/loose parsers)
and decides:

* whether a complete representation was obtained;
* whether "zero entries" can confirm an empty feed;
* whether the failure happened in transit or during parsing.

The crucial rule: ``len(result["entries"]) == 0`` alone proves nothing. A
truncated document can parse with ``bozo=True`` and zero completed entries,
which is exactly how the interrupted subscription was mistaken for an empty
one.
"""

from __future__ import annotations

from typing import Any

import requests

from .model import (
    CONFIRMED_EMPTY,
    FEED_OK,
    HTTP_ERROR,
    INTERRUPTED,
    TRANSPORT_FAILURE,
    FetchOutcome,
)

#: Exception types that prove bytes were being transferred when the link broke
#: (response headers had already been processed by ``requests``/feedparser).
_PARTIAL_READ_ERROR_NAMES = {
    "ChunkedEncodingError",
    "IncompleteRead",
    "ProtocolError",
    "ConnectionError",
    "ReadTimeout",
    "Timeout",
}


def classify_parse_result(
    result: dict[str, Any] | None,
    raised: BaseException | None = None,
    *,
    request_issued: bool = True,
) -> FetchOutcome:
    """Classify the outcome of one ``feedparser.parse`` invocation."""

    if raised is not None:
        # feedparser itself is expected to swallow request errors in
        # ``feedparser.http.get``; reaching here means the parse call raised
        # something the wrapper did not handle (still a real dispatched call).
        return FetchOutcome(
            kind=TRANSPORT_FAILURE,
            complete_representation=False,
            empty_confirmed=False,
            bozo=True,
            error_type=type(raised).__name__,
            error=str(raised)[:300],
            request_issued=request_issued,
        )

    if result is None:
        return FetchOutcome(
            kind=TRANSPORT_FAILURE,
            complete_representation=False,
            empty_confirmed=False,
            bozo=True,
            error_type="NoResult",
            error="feedparser.parse returned no result",
            request_issued=request_issued,
        )

    bozo = bool(result.get("bozo"))
    bozo_exception = result.get("bozo_exception")
    status = result.get("status")
    entries = result.get("entries") or []
    version = result.get("version")

    error_type = (
        type(bozo_exception).__name__ if bozo_exception is not None else None
    )
    error = str(bozo_exception)[:300] if bozo_exception is not None else None

    # An explicit HTTP error status means the server answered but the
    # representation is not the requested feed.
    if isinstance(status, int) and status >= 400:
        return FetchOutcome(
            kind=HTTP_ERROR,
            complete_representation=False,
            empty_confirmed=False,
            bozo=bozo or True,
            entries=len(entries),
            version=version,
            status=status,
            error_type=error_type or "HTTPError",
            error=error or f"HTTP {status}",
            request_issued=request_issued,
        )

    if bozo:
        # A requests-level exception carrying a partial-read / connection
        # signature means headers (and possibly part of the body) arrived but
        # the representation never completed. A SAX/SGML exception means the
        # body was truncated or malformed mid-document. Both are
        # "interrupted" for scheduling purposes: quota was spent, the feed is
        # not complete, and emptiness cannot be confirmed.
        kind = INTERRUPTED
        if isinstance(bozo_exception, requests.RequestException):
            kind = INTERRUPTED
        elif error_type in _PARTIAL_READ_ERROR_NAMES:
            kind = INTERRUPTED
        elif error_type in {"SAXParseException", "SAXException", "ExpatError"}:
            kind = INTERRUPTED
        return FetchOutcome(
            kind=kind,
            complete_representation=False,
            empty_confirmed=False,
            bozo=True,
            entries=len(entries),
            version=version,
            status=status if isinstance(status, int) else None,
            error_type=error_type,
            error=error,
            request_issued=request_issued,
        )

    # Non-bozo: the parser consumed a complete, accepted representation.
    if len(entries) == 0:
        return FetchOutcome(
            kind=CONFIRMED_EMPTY,
            complete_representation=True,
            empty_confirmed=True,
            bozo=False,
            entries=0,
            version=version,
            status=status if isinstance(status, int) else None,
            request_issued=request_issued,
        )

    return FetchOutcome(
        kind=FEED_OK,
        complete_representation=True,
        empty_confirmed=False,
        bozo=False,
        entries=len(entries),
        version=version,
        status=status if isinstance(status, int) else None,
        request_issued=request_issued,
    )
