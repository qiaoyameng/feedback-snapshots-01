"""Invariant tests for the GSB-62827 three-feed dispatch scenario.

These tests drive the real :func:`feedparser.parse` call path through local
``responses`` feeds and a :class:`~gsb62827.clock.FakeClock`. They verify the
incident requirements directly:

* the legal empty feed is classified confirmed-empty and never extra-retried;
* the header-then-truncation feed spends quota, is marked incomplete, and
  succeeds on a later cooldown-gated retry;
* the seat-starved subscription never issues a request or spends quota and
  receives its first seat (also across a persisted session restart);
* per-site cooldown/budget gates never block dispatchable other sites;
* scheduler audit calls, budget ledger and ``responses`` wire history agree.
"""

from __future__ import annotations

import responses

import feedparser

from gsb62827.classify import classify_parse_result
from gsb62827.clock import T0, FakeClock
from gsb62827.demo import run as run_demo
from gsb62827.fetcher import FeedparserFetcher
from gsb62827.legacy import simulate_legacy_alpha
from gsb62827.model import SubscriptionSpec
from gsb62827.scheduler import Scheduler
from gsb62827.scenario import (
    BUDGET_LIMITS,
    EMPTY_ATOM,
    PENDING_FULL_ATOM,
    URL_ALPHA,
    URL_BETA,
    URL_GAMMA,
    LocalFeedScript,
    build_specs,
    wire_call_counts,
)


def _scheduler(tmp_path, clock, *, specs=None, limits=None, seats=2,
               state_name="state.json"):
    return Scheduler.create(
        clock,
        FeedparserFetcher(),
        specs or build_specs(),
        limits or BUDGET_LIMITS,
        seats_per_tick=seats,
        state_path=tmp_path / state_name,
    )


def test_classifier_confirms_legal_empty_atom():
    result = feedparser.parse(EMPTY_ATOM)
    outcome = classify_parse_result(result)

    assert result.bozo is False
    assert result.version == "atom10"
    assert len(result.entries) == 0
    assert outcome.kind == "confirmed_empty"
    assert outcome.complete_representation is True
    assert outcome.empty_confirmed is True


def test_classifier_refuses_to_confirm_truncated_zero_entry_feed():
    truncated = PENDING_FULL_ATOM[: len(PENDING_FULL_ATOM) // 5]
    result = feedparser.parse(truncated)
    outcome = classify_parse_result(result)

    assert bool(result.bozo) is True
    assert outcome.bozo is True
    assert outcome.kind == "interrupted"
    assert outcome.complete_representation is False
    assert outcome.empty_confirmed is False


def test_initial_tick_distinguishes_empty_interrupted_and_no_seat(tmp_path):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsp:
        LocalFeedScript().install(rsp)
        scheduler = _scheduler(tmp_path, FakeClock(T0))

        report = scheduler.tick(T0)

        assert report.dispatched_ids == ["alpha-empty", "beta-broken"]
        assert [skip.subscription_id for skip in report.skipped] == [
            "gamma-pending"
        ]
        assert report.skipped[0].reason == "no_seat"

        alpha = scheduler.calls_for("alpha-empty")[0]
        beta = scheduler.calls_for("beta-broken")[0]
        assert alpha.outcome == "confirmed_empty"
        assert alpha.bozo is False
        assert alpha.entries == 0
        assert alpha.version == "atom10"
        assert alpha.status == 200

        assert beta.outcome == "interrupted"
        assert beta.bozo is True
        assert beta.error_type  # ChunkedEncodingError / IncompleteRead signature

        assert scheduler.calls_for("gamma-pending") == []
        assert scheduler.budget_balance("empty.test") == 5
        assert scheduler.budget_balance("broken.test") == 5
        assert scheduler.budget_balance("pending.test") == 6

        assert wire_call_counts(rsp) == {URL_ALPHA: 1, URL_BETA: 1}
        assert len(rsp.calls) == 2
        assert len(scheduler.budget_entries) == 2

        states = scheduler.subscriptions
        assert states["alpha-empty"].next_due == T0 + 1800
        assert states["beta-broken"].next_due == T0 + 900
        assert scheduler.sites["broken.test"].cooldown_until == T0 + 900
        assert states["gamma-pending"].next_due == T0
        assert states["gamma-pending"].status == "awaiting_seat"


def test_restart_resumes_then_beta_recovers_and_alpha_keeps_cadence(tmp_path):
    state_path = tmp_path / "state.json"

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsp:
        LocalFeedScript().install(rsp)

        first = Scheduler.create(
            FakeClock(T0),
            FeedparserFetcher(),
            build_specs(),
            BUDGET_LIMITS,
            seats_per_tick=2,
            state_path=state_path,
        )
        first.tick(T0)
        first.save()

        # Session restart: a brand-new scheduler loads the persisted progress.
        resumed = Scheduler.restore(state_path, FakeClock(T0 + 300),
                                    FeedparserFetcher())
        assert {sid: state.attempts
                for sid, state in resumed.subscriptions.items()} == {
            "alpha-empty": 1,
            "beta-broken": 1,
            "gamma-pending": 0,
        }

        restart_tick = resumed.tick(T0 + 300)
        assert restart_tick.dispatched_ids == ["gamma-pending"]
        gamma_first = resumed.calls_for("gamma-pending")[0]
        assert gamma_first.ts == T0 + 300
        assert gamma_first.outcome == "feed_ok"
        assert gamma_first.entries == 1
        # Beta's site is still cooling; it must not be retried yet.
        assert len(resumed.calls_for("beta-broken")) == 1

        probe = resumed.tick(T0 + 600)
        assert probe.dispatched == []
        assert probe.skipped == []

        retry = resumed.tick(T0 + 900)
        assert retry.dispatched_ids == ["beta-broken"]
        beta_calls = resumed.calls_for("beta-broken")
        assert [call.outcome for call in beta_calls] == [
            "interrupted",
            "feed_ok",
        ]
        assert beta_calls[1].ts == T0 + 900
        assert beta_calls[1].bozo is False
        assert beta_calls[1].entries == 2
        assert beta_calls[1].version == "atom10"
        assert resumed.sites["broken.test"].cooldown_until == 0.0

        scheduled_alpha = resumed.tick(T0 + 1800)
        assert scheduled_alpha.dispatched_ids == ["alpha-empty"]
        alpha_calls = resumed.calls_for("alpha-empty")
        assert [call.ts for call in alpha_calls] == [T0, T0 + 1800]
        assert all(call.outcome == "confirmed_empty" for call in alpha_calls)
        assert resumed.subscriptions["alpha-empty"].confirmed_empty_runs == 2

        resumed.tick(T0 + 2100)  # Gamma regular cadence
        resumed.tick(T0 + 2700)  # Beta regular cadence

        assert [call.ts for call in resumed.calls_for("gamma-pending")] == [
            T0 + 300,
            T0 + 2100,
        ]
        assert [call.ts for call in resumed.calls_for("beta-broken")] == [
            T0,
            T0 + 900,
            T0 + 2700,
        ]
        assert [state.next_due for state in resumed.subscriptions.values()] == [
            T0 + 3600,  # alpha
            T0 + 4500,  # beta
            T0 + 3900,  # gamma
        ]

        assert wire_call_counts(rsp) == {
            URL_ALPHA: 2,
            URL_BETA: 3,
            URL_GAMMA: 2,
        }
        assert len(resumed.calls) == 7 == len(rsp.calls)
        assert {site: state.budget_remaining
                for site, state in resumed.sites.items()} == {
            "empty.test": 4,
            "broken.test": 3,
            "pending.test": 4,
        }
        assert len(resumed.budget_entries) == 7

        # A third session can reload the final state.
        third = Scheduler.restore(
            state_path, FakeClock(T0 + 4500), FeedparserFetcher()
        )
        assert len(third.calls) == 7
        assert third.subscriptions["alpha-empty"].next_due == T0 + 3600
        assert (
            third.subscriptions["beta-broken"].status == "ok_with_entries"
        )
        assert third.sites["broken.test"].budget_remaining == 3


def test_confirmed_empty_feed_is_never_retried_before_cadence(tmp_path):
    spec = SubscriptionSpec(
        id="alpha-only",
        name="Empty only",
        url=URL_ALPHA,
        site="empty.test",
        interval=600.0,
        cooldown=900.0,
        initial_due=T0,
    )
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsp:
        rsp.add(
            responses.GET, URL_ALPHA, body=EMPTY_ATOM,
            status=200, content_type="application/atom+xml",
        )
        scheduler = _scheduler(
            tmp_path,
            FakeClock(T0),
            specs=[spec],
            limits={"empty.test": 20},
            seats=2,
        )

        first = scheduler.tick(T0)
        assert first.dispatched_ids == ["alpha-only"]
        # An immediate duplicate sweep at the same instant must not re-dispatch.
        duplicate = scheduler.tick(T0)
        assert duplicate.dispatched == []

        for step in range(1, 13):
            scheduler.tick(T0 + step * 300)

        calls = scheduler.calls_for("alpha-only")
        assert [call.ts for call in calls] == [
            T0 + 600 * k for k in range(7)
        ]
        assert all(call.outcome == "confirmed_empty" for call in calls)
        assert wire_call_counts(rsp) == {URL_ALPHA: 7}


def test_cooldown_is_per_site_and_other_sites_stay_dispatchable(tmp_path):
    cool_url = "http://cool.test/feed.xml"
    warm_url = "http://warm.test/feed.xml"
    cool_spec = SubscriptionSpec(
        id="cool", name="Cool site", url=cool_url, site="cool.test",
        interval=1800.0, cooldown=900.0, initial_due=T0,
    )
    warm_spec = SubscriptionSpec(
        id="warm", name="Warm site", url=warm_url, site="warm.test",
        interval=300.0, cooldown=900.0, initial_due=T0,
    )
    warm_feed = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Warm</title><id>http://warm.test/</id>
  <updated>2026-12-07T08:00:00Z</updated>
  <entry><title>w1</title><id>w/1</id></entry>
</feed>
"""
    cool_full = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Cool</title><id>http://cool.test/</id>
  <updated>2026-12-07T08:00:00Z</updated>
  <entry><title>c1</title><id>c/1</id></entry>
</feed>
"""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsp:
        rsp.add(responses.GET, warm_url, body=warm_feed, status=200,
                content_type="application/atom+xml")
        cool_calls = {"n": 0}

        def cool_callback(request):
            cool_calls["n"] += 1
            if cool_calls["n"] == 1:
                return (
                    200,
                    {"Content-Type": "application/atom+xml",
                     "Content-Length": str(len(cool_full))},
                    cool_full[: len(cool_full) // 4],
                )
            return (200, {"Content-Type": "application/atom+xml"}, cool_full)

        rsp.add_callback(responses.GET, cool_url, callback=cool_callback)

        scheduler = _scheduler(
            tmp_path, FakeClock(T0),
            specs=[cool_spec, warm_spec],
            limits={"cool.test": 5, "warm.test": 5},
            seats=2,
        )

        first = scheduler.tick(T0)
        assert first.dispatched_ids == ["cool", "warm"]
        assert scheduler.calls_for("cool")[0].outcome == "interrupted"
        assert scheduler.sites["cool.test"].cooldown_until == T0 + 900

        # At +300s the warm site's short cadence is due while cool is cooling.
        second = scheduler.tick(T0 + 300)
        assert second.dispatched_ids == ["warm"]
        assert len(scheduler.calls_for("warm")) == 2
        assert len(scheduler.calls_for("cool")) == 1

        # Force the cool item to look due inside its own cooldown window; the
        # per-site gate must skip it without issuing another request.
        scheduler.subscriptions["cool"].next_due = T0 + 300
        gated = scheduler.tick(T0 + 300)
        assert [skip.reason for skip in gated.skipped] == ["site_cooldown"]
        assert len(scheduler.calls_for("cool")) == 1
        assert wire_call_counts(rsp)[cool_url] == 1


def test_seat_starved_item_gets_seat_on_next_tick_without_charge(tmp_path):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsp:
        LocalFeedScript().install(rsp)
        scheduler = _scheduler(tmp_path, FakeClock(T0), seats=2)

        scheduler.tick(T0)  # Alpha + Beta take the two seats; Gamma waits.
        assert scheduler.calls_for("gamma-pending") == []
        assert scheduler.budget_balance("pending.test") == 6

        # A fresh sweep at the same instant has fresh tick seats and Alpha/Beta
        # are no longer due, so Gamma receives its first seat.
        next_tick = scheduler.tick(T0)
        assert next_tick.dispatched_ids == ["gamma-pending"]
        gamma = scheduler.calls_for("gamma-pending")[0]
        assert gamma.outcome == "feed_ok"
        assert gamma.entries == 1
        assert scheduler.budget_balance("pending.test") == 5
        assert wire_call_counts(rsp)[URL_GAMMA] == 1


def test_budget_exhaustion_skips_dispatch_without_http_call(tmp_path):
    spec = build_specs()[2]  # gamma on pending.test
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsp:
        rsp.add(responses.GET, URL_GAMMA, body=PENDING_FULL_ATOM, status=200,
                content_type="application/atom+xml")
        scheduler = _scheduler(
            tmp_path, FakeClock(T0),
            specs=[spec],
            limits={"pending.test": 0},
            seats=2,
        )
        report = scheduler.tick(T0)
        assert report.dispatched == []
        assert report.skipped[0].reason == "budget_exhausted"
        assert scheduler.calls == []
        assert len(rsp.calls) == 0


def test_legacy_naive_policy_extra_call_and_missed_grid_slot():
    spec = build_specs()[0]
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsp:
        rsp.add(responses.GET, URL_ALPHA, body=EMPTY_ATOM, status=200,
                content_type="application/atom+xml")
        contrast = simulate_legacy_alpha(spec, clock_now=T0)
        wire_calls = len(rsp.calls)

    assert len(contrast.calls) == 2
    assert all(call.outcome == "confirmed_empty" for call in contrast.calls)
    assert contrast.grid_slot == T0 + 1800
    assert contrast.retry_ts == T0 + 120
    assert contrast.rescheduled_next == T0 + 1920
    assert contrast.grid_slot_missed is True
    assert wire_calls == 2


def test_demo_main_end_to_end_writes_report_and_passes(tmp_path):
    exit_code = run_demo(tmp_path)
    assert exit_code == 0
    assert (tmp_path / "report.md").exists()
    assert (tmp_path / "state.json").exists()
    state = __import__("json").loads((tmp_path / "state.json").read_text())
    assert state["version"] == 1
    assert len(state["calls"]) == 7
    assert len(state["budget_entries"]) == 7
