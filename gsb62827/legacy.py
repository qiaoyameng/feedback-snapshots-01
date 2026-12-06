"""Executable reconstruction of the incident (legacy) retry policy.

This module is a *contrast*, not part of the corrected scheduler. The original
duty pipeline keyed every "0 entries" row off ``len(feed.entries)`` and retried
all three subscriptions. For the confirmed-empty Alpha feed that policy:

1. spends an extra site request on an already-complete representation;
2. re-anchors the subscription cadence on the retry attempt, so the fixed next
   scheduled slot (T0 + interval) is no longer due and is effectively missed.

The simulation runs the genuine ``feedparser.parse`` path against the same
local empty-feed response and a controlled clock, so the contrast is evidence
rather than assertion.
"""

from __future__ import annotations

from dataclasses import dataclass

from .clock import T0, format_hm
from .fetcher import FeedparserFetcher, Fetcher
from .model import SubscriptionSpec


@dataclass
class LegacyCall:
    ts: float
    attempt: int
    entries: int | None
    bozo: bool
    outcome: str


@dataclass
class LegacyContrast:
    calls: list[LegacyCall]
    grid_slot: float
    retry_ts: float
    rescheduled_next: float
    grid_slot_missed: bool

    def render(self) -> list[str]:
        lines = [
            "## Legacy policy contrast (\"0 entries\" => retry everything)",
            "",
            "The legacy rule treats an empty entry list as failure and retries "
            "immediately after a short retry delay, then re-anchors the normal "
            "cadence on the last attempt.",
            "",
            "| time | attempt | entries | bozo | outcome |",
            "| --- | --- | --- | --- | --- |",
        ]
        for call in self.calls:
            lines.append(
                f"| {format_hm(call.ts)} | #{call.attempt} | {call.entries} | "
                f"{call.bozo} | {call.outcome} |"
            )
        lines += [
            "",
            f"- Fixed scheduled slot for Alpha: **{format_hm(self.grid_slot)}** "
            f"(T0 + interval).",
            f"- Legacy retry ran at **{format_hm(self.retry_ts)}** and the policy "
            f"rescheduled the next check to "
            f"**{format_hm(self.rescheduled_next)}** (retry + interval).",
            f"- The {format_hm(self.grid_slot)} scheduled check is therefore "
            f"**{'MISSED' if self.grid_slot_missed else 'kept'}** "
            f"(the subscription is not due at the grid slot).",
            "- Extra quota spent on Alpha: **1 additional request** "
            "(2 calls instead of the corrected single call at T0).",
            "",
        ]
        return lines


def simulate_legacy_alpha(
    spec: SubscriptionSpec,
    clock_now: float = T0,
    *,
    retry_delay: float = 120.0,
    interval: float = 1800.0,
    fetcher: Fetcher | None = None,
) -> LegacyContrast:
    """Run the naive zero-retry policy for the confirmed-empty Alpha feed."""
    fetcher = fetcher or FeedparserFetcher()
    calls: list[LegacyCall] = []

    first = fetcher.fetch(spec, attempt=1)
    calls.append(
        LegacyCall(
            ts=clock_now,
            attempt=1,
            entries=first.outcome.entries,
            bozo=first.outcome.bozo,
            outcome=first.outcome.kind,
        )
    )

    # Naive rule: zero entries looks like failure -> retry after a short delay.
    retry_ts = clock_now + retry_delay
    second = fetcher.fetch(spec, attempt=2)
    calls.append(
        LegacyCall(
            ts=retry_ts,
            attempt=2,
            entries=second.outcome.entries,
            bozo=second.outcome.bozo,
            outcome=second.outcome.kind,
        )
    )

    grid_slot = clock_now + interval
    # Bug: the retry overwrites the cadence anchor.
    rescheduled_next = retry_ts + interval
    return LegacyContrast(
        calls=calls,
        grid_slot=grid_slot,
        retry_ts=retry_ts,
        rescheduled_next=rescheduled_next,
        grid_slot_missed=rescheduled_next > grid_slot,
    )
