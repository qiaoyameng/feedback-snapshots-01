"""Crash recovery, checkpoint semantics and re-read ratio guarantees."""

from __future__ import annotations

from fact_table import FactTable
from fact_table.model import build_token
from fact_table.runner import drain_stream
from fact_table.scenario import run_recovery_demo
from fact_table.sources import ScriptedChangeLog, make_change


def test_recovery_demo_recovers_gap_with_less_than_ten_percent_reread(tmp_path) -> None:
    report = run_recovery_demo(tmp_path / "recovery", total=4_000, confirmed=3_800)
    assert report.passes()
    assert report.reread_events == 200
    assert report.reread_ratio == 0.05
    assert report.gap_recovered is True
    assert report.final_fact_count == 4_000
    assert report.all_origins_confirmed is True


def test_full_scale_recovery_ratio_is_two_and_a_half_percent(tmp_path) -> None:
    report = run_recovery_demo(tmp_path / "recovery-120k", total=120_000, confirmed=117_000)
    assert report.gap_recovered
    assert report.final_fact_count == 120_000
    assert report.reread_events == 3_000
    assert report.reread_ratio == 0.025
    assert report.reread_ratio < 0.1


def test_empty_batch_head_never_advances_confirmed_checkpoint(tmp_path) -> None:
    """Empty-batch postBatchResumeToken must not become the resume checkpoint."""
    db_path = tmp_path / "ledger.sqlite3"
    log = ScriptedChangeLog()
    for index in range(1, 11):
        log.add(
            make_change(
                index,
                "insert",
                db="ingest",
                coll="old_instance",
                document_key={"_id": index},
                full_document={"_id": index},
                origin_id=f"event-{index}",
            )
        )

    table = FactTable(path=db_path)
    table.apply_batch(log.entries[:5], watcher_id="coll")
    assert table.checkpoint("coll")["confirmed_seq"] == 5

    # The source cursor then observes the end of an empty batch at position 10.
    table.record_head("coll", token=build_token(10), seq=10)
    assert table.stream_head("coll")["head_seq"] == 10
    assert table.checkpoint("coll")["confirmed_seq"] == 5
    table.close()

    # Reopen as a new process and resume from the CONFIRMED checkpoint.
    reopened = FactTable(path=db_path)
    checkpoint = reopened.checkpoint("coll")
    recovery_stream = log.open_stream(
        "coll",
        db="ingest",
        coll="old_instance",
        resume_after={"_data": checkpoint["confirmed_token"]},
    )
    drain_stream(reopened, "coll", recovery_stream, batch_size=100)

    assert recovery_stream.emitted == 5
    assert reopened.fact_count() == 10
    gap = reopened.facts(origin_id="event-10")
    assert len(gap) == 1
    reopened.close()


def test_checkpoint_committed_atomically_with_facts(tmp_path) -> None:
    db_path = tmp_path / "atomic.sqlite3"
    table = FactTable(path=db_path)
    events = [
        make_change(
            index,
            "insert",
            db="d",
            coll="c",
            document_key={"_id": index},
            full_document={"_id": index},
            origin_id=f"o-{index}",
        )
        for index in range(1, 51)
    ]
    result = table.apply_batch(events, watcher_id="w")
    assert result.confirmed == 50
    checkpoint = table.checkpoint("w")
    assert checkpoint["confirmed_seq"] == 50
    assert checkpoint["confirmed_token"] == "resume-000000000050"
    table.close()

    reopened = FactTable(path=db_path)
    assert reopened.checkpoint("w")["confirmed_seq"] == 50
    assert reopened.fact_count() == 50
    assert reopened.integrity_report()["unique"] is True
    assert reopened.integrity_report()["checkpoint_ahead"] == []
    reopened.close()


def test_recovery_reread_overlap_is_idempotent(tmp_path) -> None:
    db_path = tmp_path / "idem.sqlite3"
    log = ScriptedChangeLog()
    for index in range(1, 1001):
        log.add(
            make_change(
                index,
                "insert",
                db="ingest",
                coll="old_instance",
                document_key={"_id": index},
                full_document={"_id": index},
                origin_id=f"rec-{index:06d}",
            )
        )

    table = FactTable(path=db_path)
    table.apply_batch(log.entries[:950], watcher_id="coll")
    pre_crash_token = {"_data": table.checkpoint("coll")["confirmed_token"]}
    table.close()

    reopened = FactTable(path=db_path)
    first_recovery = log.open_stream(
        "coll", db="ingest", coll="old_instance", resume_after=pre_crash_token
    )
    drain_stream(reopened, "coll", first_recovery)
    assert reopened.fact_count() == 1_000

    # Another recovery from the same durable checkpoint re-reads the tail;
    # confirmation must stay idempotent.
    second_recovery = log.open_stream(
        "coll", db="ingest", coll="old_instance", resume_after=pre_crash_token
    )
    drain_stream(reopened, "coll", second_recovery)
    assert reopened.fact_count() == 1_000
    tail_facts = [fact for fact in reopened.facts() if (fact["first_seq"] or 0) > 950]
    assert len(tail_facts) == 50
    assert all(fact["delivery_count"] == 2 for fact in tail_facts)
    reopened.close()
