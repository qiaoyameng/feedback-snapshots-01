"""Assertions for the local consumer-recovery diagnostic."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from recovery_demo.scenario import Paths

SAMPLE_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = SAMPLE_ROOT.parent.parent
SRC = REPO_ROOT / "src"


@pytest.fixture(scope="session")
def report(tmp_path_factory) -> dict:
    from recovery_demo.scenario import run_all

    paths = Paths(tmp_path_factory.mktemp("report"))
    return run_all(paths)


def test_topic_is_one_hundred_thousand_events(report: dict) -> None:
    assert report["populate"]["messages"] == 100_000


def test_legacy_ledger_hides_the_hole(report: dict) -> None:
    before = report["diagnose"]["before"]
    legacy = before["legacy_max_ledger"]
    positions = before["position_ledger"]
    # The old ledger only knows the maximum; partition 1 has a hole before it.
    assert legacy["1"] == 12_199
    assert positions["1"] == 99
    assert before["partitions"][1]["pending"]


def test_lost_ack_is_not_treated_as_success(report: dict) -> None:
    lost = report["diagnose"]["lost_ack_acceptance"]
    assert lost["min_accepted"] == 200
    assert lost["accepted_count"] == 100
    assert report["diagnose"]["p1_confirmed_through"] == 99


def test_in_flight_writes_are_fenced(report: dict) -> None:
    notes = report["prepare"]["crash"]["notes"]
    assert any("fenced" in note for note in notes)
    # The in-flight slice is refused and later filled by recovery.
    assert report["diagnose"]["p2_confirmed_through"] == 149
    assert report["diagnose"]["before"]["position_ledger"]["2"] == 149


def test_recovery_reads_far_less_than_full_replay(report: dict) -> None:
    recovered_reads = report["recover"]["reads"]["messages_read"]
    full_reads = report["verify"]["baseline_reads"]["messages_read"]
    assert full_reads == 100_000
    assert recovered_reads < full_reads / 10
    assert recovered_reads == report["diagnose"]["before"]["planned_reads"]
    assert recovered_reads == 2_580


def test_recovered_state_matches_uninterrupted_replay(report: dict) -> None:
    verify = report["verify"]
    assert verify["identical"] is True
    assert verify["mismatches"] == []
    assert all(row["match"] for row in verify["per_partition"])


def test_each_partition_matches_on_its_own(report: dict) -> None:
    for row in report["verify"]["per_partition"]:
        assert row["confirmed_through"] == row["full_replay_through"]
        assert row["confirmed_through"] == 12_499


def test_delayed_ack_is_fenced_on_own_and_foreign_partitions(report: dict) -> None:
    for label in ("own_partition", "cross_partition"):
        result = report["stale_ack"][label]
        assert result["outcome"] == "FencedError"
        assert result["position_after"] == result["position_before"]
        # The legacy ledger accepted it, which is the reported bug.
        assert result["legacy_would_lift"] is True


def test_authorized_correction_applies(report: dict) -> None:
    business = report["correction"]["recovered"]["business"]
    assert business["acct-140"]["event_id"] == "evt-0-240"
    assert business["acct-140"]["revision"] == 1
    assert report["correction"]["baseline"]["business"]["acct-140"]["revision"] == 1


def test_unauthorized_correction_is_rejected(report: dict) -> None:
    business = report["correction"]["recovered"]["business"]
    # acct-3877 keeps its genuine earlier revision (partition 0, offset 3877),
    # untouched by the forged correction at partition 3, offset 777.
    assert business["acct-3877"]["event_id"] == "evt-0-3877"
    assert business["acct-3877"]["revision"] == 0
    rejections = report["correction"]["recovered"]["rejections"]
    assert len(rejections) == 1
    assert rejections[0]["partition"] == 3
    assert rejections[0]["offset"] == 777


def test_partitions_do_not_block_one_another(tmp_path: Path) -> None:
    """A healthy partition finishes while a slow partition is still pending."""
    from recovery_demo.broker import LocalTopic, ReadMeter
    from recovery_demo.recovery import build_plans, recover_partition
    from recovery_demo.scenario import Paths, populate_topic, prepare
    from recovery_demo.store import open_store
    from recovery_demo.topic import RECOVERY_GENERATION

    paths = Paths(tmp_path / "independent")
    paths.reset()
    populate_topic(paths)
    prepare(paths)
    topic = LocalTopic(paths.topic)
    conn = open_store(paths.state)
    try:
        plans = build_plans(conn, topic)
        # Partition 3 is healthy: no holes and only the 300-offset tail.
        healthy = next(p for p in plans if p.partition == 3)
        slow = next(p for p in plans if p.partition == 1)
        assert not healthy.pending and slow.pending

        meter = ReadMeter()
        done = recover_partition(
            conn, topic, healthy, RECOVERY_GENERATION, meter, "healthy-worker"
        )
        assert done["confirmed_through_after"] == 12_499
        # Only this partition's own tail was read; the slow partition is
        # untouched and still has its hole.
        assert meter.by_partition == {3: 300}
        slow_before = conn.execute(
            "SELECT contiguous FROM positions WHERE partition = 1"
        ).fetchone()[0]
        assert slow_before == 99

        # A worker for the slow partition can then finish on its own.
        slow_plan = next(p for p in build_plans(conn, topic) if p.partition == 1)
        done_slow = recover_partition(
            conn, topic, slow_plan, RECOVERY_GENERATION, meter, "slow-worker"
        )
        assert done_slow["confirmed_through_after"] == 12_499
    finally:
        conn.close()
        topic.close()


def test_process_exit_then_restart(tmp_path: Path) -> None:
    """Run prepare and recover in separate interpreter processes."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join((str(SRC), str(SAMPLE_ROOT)))
    workdir = tmp_path / "artifacts"
    commands = [
        [sys.executable, "-m", "recovery_demo", "prepare", "--workdir", str(workdir)],
        [sys.executable, "-m", "recovery_demo", "recover", "--workdir", str(workdir)],
    ]
    first = subprocess.run(
        commands[0], cwd=SAMPLE_ROOT, env=env, capture_output=True, text=True
    )
    assert first.returncode == 0, first.stderr
    # The first process created the interrupted state; nothing is in memory.
    assert json.loads(first.stdout)["prepare"]["read_messages"] > 0

    second = subprocess.run(
        commands[1], cwd=SAMPLE_ROOT, env=env, capture_output=True, text=True
    )
    assert second.returncode == 0, second.stderr
    report = json.loads(second.stdout)
    assert report["verify"]["identical"] is True
    assert report["recover"]["reads"]["messages_read"] < 10_000


def test_sdk_round_trip_is_used(report: dict) -> None:
    """Recovery reads every planned offset exactly once through the SDK."""
    from recovery_demo.topic import event_for

    by_partition = report["recover"]["reads"]["by_partition"]
    assert set(by_partition) == set(range(8))
    assert sum(by_partition.values()) == report["recover"]["reads"]["messages_read"]
    expected = event_for(3, 0)
    assert expected.get_id() == "evt-3-0"
    assert expected.get_extension("bizseq") == 3 * 12_500