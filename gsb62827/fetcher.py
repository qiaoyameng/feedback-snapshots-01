"""Fetch feeds through the real :mod:`feedparser` call path.

The scenario wires the HTTP transport with local ``responses`` mocks (see
:mod:`gsb62827.scenario`), but the parser under test is the genuine
``feedparser.parse`` function. No feedparser internals are mocked.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import feedparser

from .classify import classify_parse_result
from .model import FetchOutcome, SubscriptionSpec


@dataclass
class FetchResult:
    """What one dispatch learned from the real parse call."""

    outcome: FetchOutcome
    result: dict[str, Any] | None
    raised: BaseException | None = None


class Fetcher(Protocol):
    def fetch(self, spec: SubscriptionSpec, attempt: int) -> FetchResult:
        """Perform one real subscription fetch/parse."""


class FeedparserFetcher:
    """Default fetcher: ``feedparser.parse(url)`` over the configured transport."""

    def fetch(self, spec: SubscriptionSpec, attempt: int) -> FetchResult:
        raised: BaseException | None = None
        result: dict[str, Any] | None = None
        try:
            result = feedparser.parse(spec.url)
        except Exception as exc:  # noqa: BLE001 - one bad feed must not kill a tick
            raised = exc
        outcome = classify_parse_result(result, raised)
        return FetchResult(outcome=outcome, result=result, raised=raised)
