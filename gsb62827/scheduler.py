"""Tick-based subscription scheduler with per-site quota, seats and cooldown.

Design rules enforced here (the corrected behavior the incident demanded):

* A dispatch is the only thing that consumes site budget and creates a real
  ``feedparser.parse`` task call. A task that never acquires a tick seat is
  neither called nor charged.
* Results are classified from the real parse result. A *confirmed empty* feed
  is a success with a normal cadence ``next_due``; it is never retried just
  because it has zero entries.
* An interrupted / failed fetch schedules one retry after the *site* cooldown
  and arms that site's cooldown. Cooldown and budget are per-site, so a
  cooling site never blocks dispatchable items on other sites.
* All progress (counters, ``next_due``, cooldown deadlines, budget balances,
  audit log) is persisted as JSON. A new :class:`Scheduler` restored from the
  same file continues exactly where the previous session stopped.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .clock import Clock, FakeClock
from .fetcher import FeedparserFetcher, Fetcher
from .model import (
    AWAITING_SEAT,
    BUDGET_WAIT_STATUS,
    CONFIRMED_EMPTY,
    CONFIRMED_EMPTY_STATUS,
    COOLDOWN_STATUS,
    FAILED_STATUS,
    INCOMPLETE_STATUS,
    OK_STATUS,
    PENDING_FIRST,
    SKIP_BUDGET_EXHAUSTED,
    SKIP_NO_SEAT,
    SKIP_SITE_COOLDOWN,
    SUCCESS_KINDS,
    BudgetEntry,
    CallRecord,
    SkipRecord,
    SubscriptionSpec,
    SubscriptionState,
    SiteState,
    TickReport,
)

STATE_VERSION = 1


class Scheduler:
    """Dispatches due subscriptions under per-site gates and tick seats."""

    def __init__(
        self,
        clock: Clock,
        fetcher: Fetcher,
        specs: list[SubscriptionSpec],
        sites: dict[str, SiteState],
        *,
        seats_per_tick: int = 2,
        state_path: str | Path | None = None,
        budget_entries: list[BudgetEntry] | None = None,
        calls: list[CallRecord] | None = None,
        skips: list[SkipRecord] | None = None,
    ) -> None:
        self.clock = clock
        self.fetcher = fetcher
        self.specs = {spec.id: spec for spec in specs}
        self.sites = sites
        self.seats_per_tick = seats_per_tick
        self.state_path = Path(state_path) if state_path is not None else None
        self.budget_entries = budget_entries or []
        self.calls = calls or []
        self.skips = skips or []
        self.subscriptions: dict[str, SubscriptionState] = {
            spec.id: SubscriptionState(
                id=spec.id,
                url=spec.url,
                site=spec.site,
                interval=spec.interval,
                cooldown=spec.cooldown,
                status=PENDING_FIRST,
                next_due=spec.initial_due,
            )
            for spec in specs
        }

    # ------------------------------------------------------------------
    # Construction / persistence
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        clock: Clock,
        fetcher: Fetcher,
        specs: list[SubscriptionSpec],
        budget_limits: dict[str, int],
        *,
        seats_per_tick: int = 2,
        state_path: str | Path | None = None,
    ) -> "Scheduler":
        """Create a fresh scheduler for a first session."""
        sites = {
            site: SiteState(
                site=site,
                budget_limit=limit,
                budget_remaining=limit,
            )
            for site, limit in budget_limits.items()
        }
        scheduler = cls(
            clock,
            fetcher,
            specs,
            sites,
            seats_per_tick=seats_per_tick,
            state_path=state_path,
        )
        scheduler.save()
        return scheduler

    @classmethod
    def restore(
        cls,
        state_path: str | Path,
        clock: Clock,
        fetcher: Fetcher | None = None,
    ) -> "Scheduler":
        """Load a scheduler from a persisted session state file."""
        path = Path(state_path)
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != STATE_VERSION:
            raise ValueError(f"unsupported state version: {data.get('version')!r}")

        specs = [SubscriptionSpec.from_dict(item) for item in data["specs"]]
        sites = {
            site: SiteState.from_dict(item)
            for site, item in data["sites"].items()
        }
        scheduler = cls(
            clock=clock,
            fetcher=fetcher or FeedparserFetcher(),
            specs=specs,
            sites=sites,
            seats_per_tick=data.get("seats_per_tick", 2),
            state_path=path,
            budget_entries=[
                BudgetEntry(**item) for item in data.get("budget_entries", [])
            ],
            calls=[CallRecord(**item) for item in data.get("calls", [])],
            skips=[SkipRecord(**item) for item in data.get("skips", [])],
        )
        scheduler.subscriptions = {
            item["id"]: SubscriptionState.from_dict(item)
            for item in data["subscriptions"]
        }
        return scheduler

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "saved_at": self.clock.now(),
            "seats_per_tick": self.seats_per_tick,
            "specs": [spec.to_dict() for spec in self.specs.values()],
            "sites": {site: state.to_dict() for site, state in self.sites.items()},
            "subscriptions": [
                state.to_dict() for state in self.subscriptions.values()
            ],
            "budget_entries": [entry.to_dict() for entry in self.budget_entries],
            "calls": [call.to_dict() for call in self.calls],
            "skips": [skip.to_dict() for skip in self.skips],
        }

    def save(self, path: str | Path | None = None) -> Path | None:
        """Atomically persist the session state."""
        target = Path(path) if path is not None else self.state_path
        if target is None:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=False),
            encoding="utf-8",
        )
        os.replace(tmp, target)
        return target

    # ------------------------------------------------------------------
    # Tick logic
    # ------------------------------------------------------------------

    def tick(self, now: float | None = None) -> TickReport:
        """Run one dispatch sweep at ``now`` (defaults to the clock)."""
        current = self.clock.now() if now is None else now
        report = TickReport(ts=current)

        candidates = sorted(
            (
                state
                for state in self.subscriptions.values()
                if state.next_due <= current
            ),
            key=lambda state: (state.next_due, state.id),
        )

        seats_left = self.seats_per_tick
        for index, state in enumerate(candidates):
            spec = self.specs[state.id]
            site = self.sites[state.site]

            if current < site.cooldown_until:
                state.status = COOLDOWN_STATUS
                self._record_skip(
                    report,
                    current,
                    state,
                    SKIP_SITE_COOLDOWN,
                    detail=f"cooldown until {site.cooldown_until:.0f}",
                )
                continue

            if site.budget_remaining <= 0:
                state.status = BUDGET_WAIT_STATUS
                self._record_skip(
                    report,
                    current,
                    state,
                    SKIP_BUDGET_EXHAUSTED,
                    detail=f"budget limit {site.budget_limit} spent",
                )
                continue

            if seats_left <= 0:
                # This item and every later candidate lose the seat lottery.
                for leftover in candidates[index:]:
                    leftover.status = AWAITING_SEAT
                    self._record_skip(
                        report,
                        current,
                        leftover,
                        SKIP_NO_SEAT,
                        detail=(
                            f"tick seats exhausted "
                            f"({self.seats_per_tick} per tick)"
                        ),
                    )
                break

            seats_left -= 1
            self._dispatch(state, spec, current, report)

        self.save()
        return report

    def _dispatch(
        self,
        state: SubscriptionState,
        spec: SubscriptionSpec,
        current: float,
        report: TickReport,
    ) -> None:
        state.attempts += 1
        attempt = state.attempts
        site = self.sites[spec.site]
        site.calls += 1

        # Quota is consumed by the real request that is about to be issued.
        site.budget_remaining -= 1
        self.budget_entries.append(
            BudgetEntry(
                seq=len(self.budget_entries) + 1,
                ts=current,
                site=spec.site,
                subscription_id=spec.id,
                attempt=attempt,
                delta=-1,
                balance_after=site.budget_remaining,
                reason=f"dispatch attempt {attempt}",
            )
        )

        fetch_result = self.fetcher.fetch(spec, attempt)
        outcome = fetch_result.outcome

        call = CallRecord(
            seq=len(self.calls) + 1,
            ts=current,
            subscription_id=spec.id,
            site=spec.site,
            url=spec.url,
            attempt=attempt,
            outcome=outcome.kind,
            bozo=outcome.bozo,
            entries=outcome.entries,
            version=outcome.version,
            status=outcome.status,
            error_type=outcome.error_type,
            error=outcome.error,
            quota_charged=True,
        )
        self.calls.append(call)
        report.dispatched.append(call)

        state.last_ts = current
        state.last_outcome = outcome.kind
        state.last_bozo = outcome.bozo
        state.last_entries = outcome.entries
        state.last_version = outcome.version
        state.last_status = outcome.status
        state.last_error_type = outcome.error_type
        state.last_error = outcome.error

        if outcome.kind in SUCCESS_KINDS:
            site.cooldown_until = 0.0
            if outcome.kind == CONFIRMED_EMPTY:
                state.status = CONFIRMED_EMPTY_STATUS
                state.confirmed_empty_runs += 1
            else:
                state.status = OK_STATUS
            # Normal cadence from the successful observation; never an
            # immediate retry just because the entry count was zero.
            state.next_due = current + spec.interval
        else:
            state.status = (
                INCOMPLETE_STATUS if outcome.kind == "interrupted" else FAILED_STATUS
            )
            # Retry after the per-site cooldown; the site stays cooling for
            # other subscriptions on the same host.
            state.next_due = current + spec.cooldown
            site.cooldown_until = current + spec.cooldown

    def _record_skip(
        self,
        report: TickReport,
        current: float,
        state: SubscriptionState,
        reason: str,
        *,
        detail: str,
    ) -> None:
        skip = SkipRecord(
            seq=len(self.skips) + 1,
            ts=current,
            subscription_id=state.id,
            site=state.site,
            reason=reason,
            detail=detail,
        )
        self.skips.append(skip)
        report.skipped.append(skip)

    # ------------------------------------------------------------------
    # Read-only views used by the report and tests
    # ------------------------------------------------------------------

    def calls_for(self, subscription_id: str) -> list[CallRecord]:
        return [call for call in self.calls if call.subscription_id == subscription_id]

    def budget_balance(self, site: str) -> int:
        return self.sites[site].budget_remaining

    def clock_now(self) -> float:
        return self.clock.now()

    @classmethod
    def with_fake_clock(
        cls,
        start: float,
        fetcher: Fetcher,
        specs: list[SubscriptionSpec],
        budget_limits: dict[str, int],
        *,
        seats_per_tick: int = 2,
        state_path: str | Path | None = None,
    ) -> "Scheduler":
        """Convenience constructor used by tests and the demo."""
        return cls.create(
            FakeClock(start),
            fetcher,
            specs,
            budget_limits,
            seats_per_tick=seats_per_tick,
            state_path=state_path,
        )
