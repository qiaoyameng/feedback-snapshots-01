"""Deterministic fold behaviour for each ledger scenario."""

from __future__ import annotations

from decimal import Decimal

import pytest

from stepledger import (
    LedgerError,
    LedgerState,
    fold_events,
    load_event,
    load_legacy_records,
)

from .conftest import event, legacy, share

D = Decimal


def fold(records):
    return fold_events([load_event(r) for r in records])


def test_legacy_issue_lands_on_implicit_step():
    state = fold_events(
        load_legacy_records([legacy("A", "2026-01", "0.05")])
    )
    assert state.activity_months("A") == {
        "2026-01": {"MAIN": D("0.05")}
    }


def test_approval_issue_splits_total_across_steps():
    state = fold(
        [
            event(
                "approval_issue",
                "e1",
                "A",
                "2026-01",
                shares=[
                    share("X", "0.02"),
                    share("Y", "0.02"),
                    share("Z", "0.01"),
                ],
            )
        ]
    )
    assert state.activity_months("A") == {
        "2026-01": {"X": D("0.02"), "Y": D("0.02"), "Z": D("0.01")}
    }
    assert state.activity_total("A") == D("0.05")


def test_move_month_keeps_step_identity_and_amount():
    state = fold(
        [
            event(
                "approval_issue",
                "e1",
                "A",
                "2026-01",
                shares=[
                    share("X", "0.02"),
                    share("Y", "0.02"),
                    share("Z", "0.01"),
                ],
            ),
            event(
                "move_month",
                "e2",
                "A",
                "2026-01",
                steps=["Y"],
                target_month="2026-02",
            ),
        ]
    )
    assert state.activity_months("A") == {
        "2026-01": {"X": D("0.02"), "Z": D("0.01")},
        "2026-02": {"Y": D("0.02")},
    }
    assert state.activity_total("A") == D("0.05")


def test_resign_replaces_all_step_quantiles_even_unchanged_ones():
    state = fold(
        [
            event(
                "approval_issue",
                "e1",
                "A",
                "2026-01",
                shares=[
                    share("X", "0.02"),
                    share("Y", "0.02"),
                    share("Z", "0.01"),
                ],
            ),
            # re-sign every step even though only one month changed
            event(
                "resign",
                "e2",
                "A",
                "2026-01",
                shares=[
                    share("X", "0.03"),
                    share("Y", "0.01"),
                    share("Z", "0.01"),
                ],
            ),
        ]
    )
    assert state.activity_months("A") == {
        "2026-01": {"X": D("0.03"), "Y": D("0.01"), "Z": D("0.01")}
    }


def test_partial_refund_reduces_only_named_step():
    state = fold(
        [
            event(
                "approval_issue",
                "e1",
                "A",
                "2026-01",
                shares=[share("X", "0.02"), share("Y", "0.02")],
            ),
            event(
                "refund",
                "e2",
                "A",
                "2026-01",
                shares=[share("X", "0.01")],
            ),
        ]
    )
    assert state.activity_months("A") == {
        "2026-01": {"X": D("0.01"), "Y": D("0.02")}
    }


def test_full_refund_removes_the_step_position():
    state = fold(
        [
            event(
                "approval_issue",
                "e1",
                "A",
                "2026-01",
                shares=[share("X", "0.02")],
            ),
            event(
                "refund",
                "e2",
                "A",
                "2026-01",
                shares=[share("X", "0.02")],
            ),
        ]
    )
    assert state.activity_months("A") == {}
    # no empty month or activity buckets are left behind
    assert state.accounts == {}
    assert state.positions == {}


def test_refund_cannot_exceed_position():
    with pytest.raises(LedgerError):
        fold(
            [
                event(
                    "approval_issue",
                    "e1",
                    "A",
                    "2026-01",
                    shares=[share("X", "0.02")],
                ),
                event(
                    "refund",
                    "e2",
                    "A",
                    "2026-01",
                    shares=[share("X", "0.03")],
                ),
            ]
        )


def test_cross_month_refund_leaves_one_cent_in_old_book():
    state = fold(
        [
            event(
                "approval_issue",
                "e1",
                "A",
                "2026-01",
                shares=[share("X", "0.02"), share("Y", "0.02")],
            ),
            event(
                "move_month",
                "e2",
                "A",
                "2026-01",
                steps=["X"],
                target_month="2026-02",
            ),
            event(
                "refund",
                "e3",
                "A",
                "2026-02",
                shares=[share("X", "0.01")],
            ),
        ]
    )
    assert state.activity_months("A") == {
        "2026-01": {"Y": D("0.02")},
        "2026-02": {"X": D("0.01")},
    }
    assert state.month_total("2026-01") == D("0.02")
    assert state.month_total("2026-02") == D("0.01")


def test_legacy_refund_applied_once_when_old_file_read_twice():
    records = [
        legacy("L", "2026-01", "0.05"),
        legacy("L", "2026-01", "-0.01"),
    ]
    first = fold_events(load_legacy_records(records))
    second = fold_events(load_legacy_records(records + records))
    assert first.activity_months("L") == {"2026-01": {"MAIN": D("0.04")}}
    # reading the refund a second time must not subtract another cent
    assert second.positions == first.positions
    assert second.events_duplicated == 2


def test_late_correction_resigns_an_older_month():
    state = fold(
        [
            event(
                "approval_issue",
                "e1",
                "A",
                "2026-01",
                shares=[share("X", "0.02"), share("Y", "0.02")],
            ),
            event(
                "correction",
                "e2",
                "A",
                "2026-03",
                target_month="2026-01",
                shares=[share("X", "0.01"), share("Z", "0.03")],
            ),
        ]
    )
    assert state.activity_months("A") == {
        "2026-01": {"X": D("0.01"), "Z": D("0.03")}
    }


def test_reissue_replaces_month_and_redelivery_is_idempotent():
    issue = event(
        "approval_issue",
        "e1",
        "A",
        "2026-01",
        shares=[share("X", "0.02"), share("Y", "0.02")],
    )
    reissue = event(
        "reissue",
        "e2",
        "A",
        "2026-01",
        shares=[share("X", "0.05")],
    )
    state = fold([issue, reissue])
    assert state.activity_months("A") == {"2026-01": {"X": D("0.05")}}
    again = fold([issue, reissue, reissue])
    assert again.positions == state.positions
    assert again.events_duplicated == 1


def test_full_replay_equals_continued_publish_fold():
    records = [
        event(
            "approval_issue",
            "e1",
            "A",
            "2026-01",
            shares=[share("X", "0.02"), share("Y", "0.02"), share("Z", "0.01")],
        ),
        event(
            "move_month",
            "e2",
            "A",
            "2026-01",
            steps=["Y"],
            target_month="2026-02",
        ),
        event(
            "correction",
            "e3",
            "A",
            "2026-03",
            target_month="2026-01",
            shares=[share("X", "0.02"), share("Z", "0.01")],
        ),
        event(
            "refund",
            "e4",
            "A",
            "2026-02",
            shares=[share("Y", "0.01")],
        ),
    ]
    # continued publishing: fold incrementally
    incremental = LedgerState()
    for record in records:
        incremental.apply(load_event(record))
    # full replay: fold the whole log at once
    replayed = fold(records)
    assert replayed.positions == incremental.positions
    assert replayed.events_applied == incremental.events_applied
    assert replayed.activity_total("A") == D("0.04")
