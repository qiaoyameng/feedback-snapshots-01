"""
Tests for the deterministic, resumable batch recomputation store.
"""

# License: BSD Style, 3 clauses.

import os

import pytest

from joblib import RecomputeStore, average_group_change, pair_change, trial_output
from joblib.recompute import _evidence_path, _result_path


def pair(before, after):
    return {"equipment": "EQ-1", "before": before, "after": after}


def ticket(ticket_id, group):
    return {"ticket_id": ticket_id, "group": group}


def sample_groups():
    # Group A: two approved changes 3 and 9 (average 6).
    # Group B: one approved change 0.
    return {
        "A": [pair(0, 3), pair(1, 10)],
        "B": [pair(2, 2)],
    }


def sample_trials():
    # One trial consuming two A tickets and one B ticket.
    return [
        {
            "trial_no": 1,
            "tickets": [ticket("A-1", "A"), ticket("A-2", "A"), ticket("B-1", "B")],
        }
    ]


def test_story_example_value():
    assert pair_change(pair(0, 3)) == 3
    assert pair_change(pair(1, 10)) == 9
    assert average_group_change(sample_groups()["A"]) == 6
    assert average_group_change(sample_groups()["B"]) == 0

    value, per_ticket = trial_output(sample_groups(), sample_trials()[0]["tickets"])
    # Two A tickets (6 each) and one B ticket (0), equal weights.
    assert value == pytest.approx(4.0)
    assert [item["ticket_id"] for item in per_ticket] == ["A-1", "A-2", "B-1"]
    assert [item["value"] for item in per_ticket] == [6.0, 6.0, 0.0]


def test_run_persists_results_and_evidence(tmp_path):
    store = RecomputeStore(tmp_path / "store")
    results = store.run(sample_trials(), sample_groups())

    assert len(results) == 1
    result = results[0]
    assert result["trial_no"] == 1
    assert result["value"] == pytest.approx(4.0)
    assert {item["ticket_id"] for item in result["per_ticket"]} == {
        "A-1",
        "A-2",
        "B-1",
    }

    evidence = store.get_evidence(1)
    assert evidence["tickets"] == sample_trials()[0]["tickets"]
    assert evidence["pairs"] == sample_groups()
    assert evidence["material_version"] == 1
    assert os.path.exists(_result_path(str(store.location), 1))
    assert os.path.exists(_evidence_path(str(store.location), 1))


def test_value_independent_of_worker_count_and_order(tmp_path):
    groups = sample_groups()
    trials = [
        {
            "trial_no": idx,
            "tickets": [
                ticket("A-{}".format(idx), "A"),
                ticket("B-{}".format(idx), "B"),
            ],
        }
        for idx in range(1, 21)
    ]

    sequential = RecomputeStore(tmp_path / "seq", n_jobs=1)
    seq_results = sequential.run(trials, groups)

    parallel = RecomputeStore(tmp_path / "par", n_jobs=2)
    shuffled = list(reversed(trials))
    par_results = parallel.run(shuffled, groups)

    by_trial = {item["trial_no"]: item for item in par_results}
    for seq_item in seq_results:
        par_item = by_trial[seq_item["trial_no"]]
        assert par_item["value"] == pytest.approx(seq_item["value"])
        assert par_item["per_ticket"] == seq_item["per_ticket"]


def test_reopen_does_not_duplicate_completed_tickets(tmp_path):
    store = RecomputeStore(tmp_path / "store", n_jobs=2)
    store.run(sample_trials(), sample_groups())

    # Reopening the same store and running again changes nothing.
    reopened = RecomputeStore(tmp_path / "store", n_jobs=1)
    reopened.run()
    assert reopened.ticket_report() == store.ticket_report()
    assert len(reopened.ticket_report()) == 3

    # Re-confirming the same trial cannot inject or duplicate tickets.
    reopened.confirm_trials(
        [{"trial_no": 1, "tickets": [ticket("A-1", "A"), ticket("NEW", "A")]}]
    )
    reopened.run()
    report_ids = [row["ticket_id"] for row in reopened.ticket_report()]
    assert sorted(report_ids) == ["A-1", "A-2", "B-1"]


def test_restart_after_partial_completion(tmp_path):
    groups = sample_groups()
    trials = [
        {"trial_no": idx, "tickets": [ticket("T-{}".format(idx), "A")]}
        for idx in range(1, 11)
    ]
    store = RecomputeStore(tmp_path / "store", n_jobs=2)
    store.run(trials, groups)

    surviving_hash = store.get_evidence(1)["change_hash"]

    # Simulate a crash: trials 2..10 never finished writing their result.
    for trial_no in range(2, 11):
        os.unlink(_result_path(str(store.location), trial_no))
        os.unlink(_evidence_path(str(store.location), trial_no))

    restarted = RecomputeStore(tmp_path / "store", n_jobs=1)
    results = restarted.run()
    assert [item["trial_no"] for item in results] == list(range(1, 11))
    assert restarted.completed_trials() == list(range(1, 11))

    # The already issued value is untouched and no ticket is counted twice.
    assert restarted.get_evidence(1)["change_hash"] == surviving_hash
    assert len(restarted.ticket_report()) == 10
    for row in restarted.ticket_report():
        assert row["value"] == pytest.approx(6.0)


def test_distinct_tickets_of_same_group_kept_apart(tmp_path):
    groups = sample_groups()
    trials = [{"trial_no": 1, "tickets": [ticket("A-1", "A"), ticket("A-2", "A")]}]
    store = RecomputeStore(tmp_path / "store")
    store.run(trials, groups)

    evidence = store.get_evidence(1)
    assert [item["ticket_id"] for item in evidence["tickets"]] == ["A-1", "A-2"]
    report = store.ticket_report()
    assert [row["ticket_id"] for row in report] == ["A-1", "A-2"]
    assert {row["value"] for row in report} == {6.0}


def test_material_correction_only_reaudits_affected_crews(tmp_path):
    groups = sample_groups()
    trials = [
        {
            "trial_no": 1,
            "tickets": [ticket("A-1", "A"), ticket("A-2", "A"), ticket("B-1", "B")],
        },
        {"trial_no": 2, "tickets": [ticket("B-1", "B"), ticket("B-2", "B")]},
        {"trial_no": 3, "tickets": [ticket("A-3", "A")]},
    ]
    store = RecomputeStore(tmp_path / "store", n_jobs=2)
    store.run(trials, groups)

    old_b_evidence = store.get_evidence(2)
    assert old_b_evidence["material_version"] == 1

    # Correct the A equipment: changes become 5 and 11 (average 8).
    corrected = {
        "A": [pair(0, 5), pair(1, 12)],
        "B": groups["B"],
    }
    summary = store.reaudit(corrected, note="later material correction")

    assert summary["affected_groups"] == ["A"]
    assert summary["impacted_trials"] == [1, 3]

    # Trial 2 never consumed an A ticket: its value and old materials stay.
    assert store.get_result(2)["value"] == pytest.approx(0.0)
    assert store.get_evidence(2)["material_version"] == 1
    assert store.get_evidence(2)["pairs"] == groups

    # Impacted trials are recomputed against the new revision.
    assert store.get_result(3)["value"] == pytest.approx(8.0)
    assert store.get_evidence(3)["material_version"] == 2
    assert store.get_result(1)["value"] == pytest.approx((8.0 + 8.0 + 0.0) / 3.0)
    assert store.get_evidence(1)["pairs"] == corrected

    # The previous material revision remains available on disk.
    legacy = store._load_material_version(1)
    assert legacy == groups


def test_material_revision_effective_from_trial(tmp_path):
    groups = sample_groups()
    trials = [
        {"trial_no": 1, "tickets": [ticket("A-1", "A")]},
        {"trial_no": 3, "tickets": [ticket("A-3", "A")]},
    ]
    store = RecomputeStore(tmp_path / "store")
    store.run(trials, groups)

    corrected = {"A": [pair(0, 5), pair(1, 12)], "B": groups["B"]}
    summary = store.reaudit(corrected, effective_from_trial=3)

    # Trial 1 predates the revision and keeps the value issued at the time.
    assert summary["impacted_trials"] == [3]
    assert store.get_evidence(1)["material_version"] == 1
    assert store.get_result(1)["value"] == pytest.approx(6.0)
    assert store.get_evidence(3)["material_version"] == 2
    assert store.get_result(3)["value"] == pytest.approx(8.0)


def test_batch_extremes_with_reopenable_evidence(tmp_path):
    groups = sample_groups()
    trials = [
        {"trial_no": 1, "tickets": [ticket("A-1", "A"), ticket("B-1", "B")]},
        {"trial_no": 2, "tickets": [ticket("B-1", "B"), ticket("B-2", "B")]},
        {"trial_no": 3, "tickets": [ticket("A-3", "A")]},
    ]
    store = RecomputeStore(tmp_path / "store")
    store.run(trials, groups)

    extremes = store.batch_extremes()
    assert extremes["min"]["trial_no"] == 2
    assert extremes["min"]["value"] == pytest.approx(0.0)
    assert extremes["max"]["trial_no"] == 3
    assert extremes["max"]["value"] == pytest.approx(6.0)

    # Credentials can be reopened and point back to the actual tickets.
    assert [item["ticket_id"] for item in extremes["min"]["evidence"]["tickets"]] == [
        "B-1",
        "B-2",
    ]
    assert extremes["max"]["evidence"]["tickets"][0]["ticket_id"] == "A-3"

    subset = store.batch_extremes([1, 2])
    assert subset["max"]["trial_no"] == 1


def test_large_batch_small_correction_touches_only_involved_trials(tmp_path):
    groups = sample_groups()
    trials = [
        {"trial_no": idx, "tickets": [ticket("B-{}".format(idx), "B")]}
        for idx in range(1, 201)
    ]
    # Only three trials ever consumed an A ticket.
    for idx in (7, 99, 150):
        trials[idx - 1]["tickets"].append(ticket("A-{}".format(idx), "A"))

    store = RecomputeStore(tmp_path / "store", n_jobs=2)
    store.run(trials, groups)

    corrected = {"A": [pair(0, 5), pair(1, 12)], "B": groups["B"]}
    summary = store.reaudit(corrected)
    assert summary["impacted_trials"] == [7, 99, 150]

    # An untouched B-only trial still carries its original value.
    assert store.get_result(1)["value"] == pytest.approx(0.0)
    assert store.get_evidence(1)["material_version"] == 1

    # An independent batch in its own store can still be completed.
    other = RecomputeStore(tmp_path / "other")
    other_results = other.run(sample_trials(), sample_groups())
    assert other_results[0]["value"] == pytest.approx(4.0)


def test_torn_journal_line_is_ignored(tmp_path):
    store = RecomputeStore(tmp_path / "store")
    store.run(sample_trials(), sample_groups())

    with open(store._journal_path, "a", encoding="utf-8") as handle:
        handle.write("{not valid json")

    reopened = RecomputeStore(tmp_path / "store")
    assert reopened._confirmed_trial_nos() == {1}
    assert reopened.get_result(1)["value"] == pytest.approx(4.0)


def test_cancel_reopen_and_append_keeps_issued_values(tmp_path):
    groups = sample_groups()
    first_trials = [
        {"trial_no": idx, "tickets": [ticket("T-{}".format(idx), "A")]}
        for idx in range(1, 4)
    ]
    store = RecomputeStore(tmp_path / "store", n_jobs=1)
    store.run(first_trials, groups)
    issued_hashes = {
        trial_no: store.get_evidence(trial_no)["change_hash"] for trial_no in (1, 2, 3)
    }
    issued_values = {
        trial_no: store.get_result(trial_no)["value"] for trial_no in (1, 2, 3)
    }

    # Reopen after cancellation with a different worker count and add the
    # remaining trials of the batch.
    reopened = RecomputeStore(tmp_path / "store", n_jobs=3)
    more_trials = [
        {"trial_no": idx, "tickets": [ticket("T-{}".format(idx), "B")]}
        for idx in range(4, 7)
    ]
    results = reopened.run(more_trials)

    assert [item["trial_no"] for item in results] == [1, 2, 3, 4, 5, 6]
    for trial_no in (1, 2, 3):
        assert reopened.get_evidence(trial_no)["change_hash"] == issued_hashes[trial_no]
        assert reopened.get_result(trial_no)["value"] == pytest.approx(
            issued_values[trial_no]
        )
    assert reopened.completed_trials() == [1, 2, 3, 4, 5, 6]

    # Every distinct ticket appears exactly once in the reopened report.
    report_ids = [row["ticket_id"] for row in reopened.ticket_report()]
    assert sorted(report_ids) == ["T-1", "T-2", "T-3", "T-4", "T-5", "T-6"]


def test_store_persists_format_version(tmp_path):
    store = RecomputeStore(tmp_path / "store")
    store.run(sample_trials(), sample_groups())
    assert store.format_version() == 1

    reopened = RecomputeStore(tmp_path / "store")
    assert reopened.format_version() == 1
    assert os.path.exists(tmp_path / "store" / "store.json")


def test_validation_errors(tmp_path):
    store = RecomputeStore(tmp_path / "store")
    with pytest.raises(ValueError, match="no consumed tickets"):
        store.run([{"trial_no": 1, "tickets": []}], sample_groups())

    with pytest.raises(ValueError, match="duplicate ticket"):
        store.confirm_trials(
            [{"trial_no": 2, "tickets": [ticket("X", "A"), ticket("X", "A")]}]
        )

    with pytest.raises(ValueError, match="unknown group"):
        trial_output(sample_groups(), [ticket("X", "Z")])

    with pytest.raises(ValueError, match="empty batch"):
        store.batch_extremes()
