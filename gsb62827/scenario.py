"""Local, deterministic scenario fixtures for the GSB-62827 incident.

Three subscriptions on three distinct sites reproduce the duty report:

* ``empty-alpha`` on ``empty.test`` — a legal, complete Atom feed with zero
  entries. This is the "normal empty" subscription; its emptiness is
  confirmable.
* ``broken-beta`` on ``broken.test`` — the first fetch is served with full
  response headers (including an honest ``Content-Length``) but the body is
  cut after a prefix, so the real ``requests``/feedparser path raises
  ``ChunkedEncodingError: IncompleteRead``. A later fetch serves the complete
  feed and parses successfully.
* ``pending-gamma`` on ``pending.test`` — the initial tick has only two dispatch
  seats; Alpha and Beta take them, so Gamma is never sent and spends no quota.
  After the session restart it receives its first seat and its full feed.

All HTTP is served by the local ``responses`` library; ``feedparser.parse``
and its real request/parsing call chain run unmodified.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import responses

from .clock import COOLDOWN, INTERVAL, T0
from .model import SubscriptionSpec

EMPTY_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Alpha Empty Feed</title>
  <subtitle>A legally empty subscription (complete representation).</subtitle>
  <link href="http://empty.test/feed.xml" rel="self"/>
  <id>http://empty.test/feed.xml</id>
  <updated>2026-12-07T08:00:00Z</updated>
  <author><name>empty.test ops</name></author>
</feed>
"""

BROKEN_FULL_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Beta Interrupted Feed</title>
  <link href="http://broken.test/feed.xml" rel="self"/>
  <id>http://broken.test/feed.xml</id>
  <updated>2026-12-07T08:00:00Z</updated>
  <entry>
    <title>Beta item one</title>
    <id>http://broken.test/entry/1</id>
    <updated>2026-12-07T07:55:00Z</updated>
    <summary>Recovered after the interrupted first read.</summary>
  </entry>
  <entry>
    <title>Beta item two</title>
    <id>http://broken.test/entry/2</id>
    <updated>2026-12-07T07:58:00Z</updated>
    <summary>The second, complete read succeeds.</summary>
  </entry>
</feed>
"""

PENDING_FULL_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Gamma First Seat Feed</title>
  <link href="http://pending.test/feed.xml" rel="self"/>
  <id>http://pending.test/feed.xml</id>
  <updated>2026-12-07T08:05:00Z</updated>
  <entry>
    <title>Gamma first dispatched item</title>
    <id>http://pending.test/entry/1</id>
    <updated>2026-12-07T08:04:00Z</updated>
    <summary>Gamma never reached the wire in the first session.</summary>
  </entry>
</feed>
"""

URL_ALPHA = "http://empty.test/feed.xml"
URL_BETA = "http://broken.test/feed.xml"
URL_GAMMA = "http://pending.test/feed.xml"

SITE_ALPHA = "empty.test"
SITE_BETA = "broken.test"
SITE_GAMMA = "pending.test"

#: Per-site request budget for the demonstrated window.
BUDGET_LIMITS: dict[str, int] = {
    SITE_ALPHA: 6,
    SITE_BETA: 6,
    SITE_GAMMA: 6,
}

SEATS_PER_TICK = 2


def build_specs() -> list[SubscriptionSpec]:
    """Build the three scenario subscriptions (all due at shift start)."""
    return [
        SubscriptionSpec(
            id="alpha-empty",
            name="Alpha · 合法空 feed",
            url=URL_ALPHA,
            site=SITE_ALPHA,
            interval=INTERVAL,
            cooldown=COOLDOWN,
            initial_due=T0,
            description="Complete legal Atom feed with zero entries.",
        ),
        SubscriptionSpec(
            id="beta-broken",
            name="Beta · 头部后中断",
            url=URL_BETA,
            site=SITE_BETA,
            interval=INTERVAL,
            cooldown=COOLDOWN,
            initial_due=T0,
            description="First response cuts the body after full headers.",
        ),
        SubscriptionSpec(
            id="gamma-pending",
            name="Gamma · 未取得席位",
            url=URL_GAMMA,
            site=SITE_GAMMA,
            interval=INTERVAL,
            cooldown=COOLDOWN,
            initial_due=T0,
            description="No tick seat in the first session; never sent.",
        ),
    ]


@dataclass
class LocalFeedScript:
    """Scripted local HTTP responses installed into a ``responses`` mock.

    The Beta site fails its first *wire* call with a length-mismatched partial
    body (the local equivalent of a connection cut after response headers)
    and serves the complete feed afterwards.
    """

    broken_first_failures: int = 1
    wire_calls: dict[str, int] = field(default_factory=dict)

    def install(self, rsp: responses.RequestsMock) -> None:
        rsp.add(
            responses.GET,
            URL_ALPHA,
            body=EMPTY_ATOM,
            status=200,
            content_type="application/atom+xml",
        )
        rsp.add(
            responses.GET,
            URL_GAMMA,
            body=PENDING_FULL_ATOM,
            status=200,
            content_type="application/atom+xml",
        )
        rsp.add_callback(
            responses.GET,
            URL_BETA,
            callback=self._beta_callback,
        )

    def _beta_callback(self, request: Any):  # noqa: ANN401 - responses request
        count = self.wire_calls.get(URL_BETA, 0)
        self.wire_calls[URL_BETA] = count + 1
        if count < self.broken_first_failures:
            # Declare the full length but serve only a prefix: requests/urllib3
            # raises IncompleteRead while reading the body, which feedparser's
            # real HTTP layer surfaces as a bozo ChunkedEncodingError.
            partial = BROKEN_FULL_ATOM[: len(BROKEN_FULL_ATOM) // 4]
            return (
                200,
                {
                    "Content-Type": "application/atom+xml",
                    "Content-Length": str(len(BROKEN_FULL_ATOM)),
                },
                partial,
            )
        return (
            200,
            {"Content-Type": "application/atom+xml"},
            BROKEN_FULL_ATOM,
        )


def wire_call_counts(rsp: responses.RequestsMock) -> dict[str, int]:
    """Count actual wire-level calls recorded by ``responses`` per URL."""
    counts: dict[str, int] = {}
    for call in rsp.calls:
        counts[call.request.url] = counts.get(call.request.url, 0) + 1
    return counts
