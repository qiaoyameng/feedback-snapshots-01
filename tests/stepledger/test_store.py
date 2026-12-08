"""Store and service behaviour: persistence, idempotency and history."""

from __future__ import annotations

import json
from decimal import Decimal

from stepledger import LedgerService

from .conftest import event, legacy, share

D = Decimal


def _seed(service):
    service.ingest_legacy_records([legacy("L", "2026-01", "0.05")])
    service.ingest_events(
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


def test_full_reopen_matches_ingest_fold(service):
    _seed(service)
    expected = service.reopen().positions
    service.close()

    reopened = LedgerService(service.store.directory).reopen()
    assert reopened.positions == expected


def test_redelivery_is_idempotent_and_reported(service):
    _seed(service)
    before = service.reopen().positions
    result = service.ingest_events(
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
    assert result.received == 1
    assert result.applied == 0
    assert result.duplicated == 1
    assert service.reopen().positions == before


def test_interrupted_publish_second_delivery_applies_once(service):
    _seed(service)
    reissue = event(
        "reissue",
        "e9",
        "A",
        "2026-01",
        shares=[share("X", "0.03"), share("Z", "0.02")],
    )
    first = service.ingest_events([reissue])
    second = service.ingest_events([reissue])
    assert first.applied == 1 and second.duplicated == 1
    state = service.reopen()
    assert state.activity_months("A")["2026-01"] == {
        "X": D("0.03"),
        "Z": D("0.02"),
    }


def test_selective_reopen_reads_only_one_activity(service):
    _seed(service)
    service.metrics.reset()
    state = service.reopen_activity("A")
    selective_reads = service.metrics.records_read
    assert set(
        activity for activity, _m, _s in state.positions
    ) == {"A"}
    service.metrics.reset()
    service.reopen()
    full_reads = service.metrics.records_read
    assert selective_reads < full_reads
    assert selective_reads == 2  # only A's two event bodies


def test_selective_change_does_not_touch_other_activities(service):
    _seed(service)
    before = service.reopen().month_report("2026-01")
    service.ingest_events(
        [
            event(
                "resign",
                "patch",
                "A",
                "2026-01",
                shares=[share("X", "0.04"), share("Z", "0.01")],
            )
        ]
    )
    after = service.reopen().month_report("2026-01")
    assert before["L"] == after["L"]
    assert after["A"] == {"X": D("0.04"), "Z": D("0.01")}


def test_index_rebuilds_from_journal_when_sidecar_missing(service):
    _seed(service)
    expected = service.reopen().positions
    expected_seq = service.store.next_seq
    service.close()
    service.store.index_path.unlink()

    rebuilt = LedgerService(service.store.directory)
    assert rebuilt.reopen().positions == expected
    assert rebuilt.store.next_seq == expected_seq
    assert rebuilt.store.index_path.exists()


def test_published_history_is_immutable_to_later_corrections(service):
    _seed(service)
    service.publish_month("2026-01")
    as_published = service.historical_report("2026-01")

    service.ingest_events(
        [
            event(
                "correction",
                "late",
                "A",
                "2026-03",
                target_month="2026-01",
                shares=[share("X", "0.05")],
            )
        ]
    )
    # historical view stays as published; current view reflects correction
    assert service.historical_report("2026-01") == as_published
    assert service.current_report("2026-01")["A"] == {"X": D("0.05")}
    assert service.historical_revisions("2026-01") == 1


def test_republish_records_a_new_revision_keeping_history(service):
    _seed(service)
    service.publish_month("2026-01")
    service.ingest_events(
        [
            event(
                "correction",
                "late",
                "A",
                "2026-03",
                target_month="2026-01",
                shares=[share("X", "0.05")],
            )
        ]
    )
    service.publish_month("2026-01")
    assert service.historical_revisions("2026-01") == 2
    first = service.historical_report("2026-01", revision=0)
    latest = service.historical_report("2026-01", revision=1)
    assert first["A"] != latest["A"]
    assert latest["A"] == {"X": D("0.05")}


def test_history_survives_process_restart(tmp_path):
    service = LedgerService(tmp_path)
    _seed(service)
    service.publish_month("2026-01")
    service.close()

    reopened = LedgerService(tmp_path)
    assert reopened.is_published("2026-01")
    assert reopened.historical_report("2026-01")["L"] == {
        "MAIN": D("0.05")
    }


def test_reconcile_groups_by_activity_month_step(service):
    _seed(service)
    reconciled = service.reconcile()
    assert reconciled["A"]["2026-01"] == {
        "X": D("0.02"),
        "Z": D("0.01"),
    }
    assert reconciled["A"]["2026-02"] == {"Y": D("0.02")}
    assert reconciled["L"]["2026-01"] == {"MAIN": D("0.05")}


def test_journal_is_one_json_envelope_per_line(service):
    _seed(service)
    lines = service.store.journal_path.read_text().splitlines()
    assert len(lines) == 3
    for line in lines:
        assert json.loads(line)["type"]


def test_legacy_file_ingestion_is_deterministic(tmp_path, service):
    path = tmp_path / "old.jsonl"
    path.write_text(
        '{"activity_id": "L", "month": "2026-01", "amount": "0.05"}\n'
        '{"activity_id": "L", "month": "2026-01", "amount": "-0.01"}\n'
    )
    service.ingest_legacy_file(path)
    # feed the same file again
    again = service.ingest_legacy_file(path)
    assert again.duplicated == 2
    assert service.reopen().activity_months("L") == {
        "2026-01": {"MAIN": D("0.04")}
    }


def test_exported_journal_round_trips_through_marshmallow(tmp_path, service):
    _seed(service)
    expected = service.reopen().positions
    export_path = tmp_path / "export.jsonl"
    service.export_journal(export_path)

    # every exported line stays a valid envelope with text money
    rows = [json.loads(line) for line in export_path.read_text().splitlines()]
    assert {row["type"] for row in rows} >= {"legacy_issue", "approval_issue"}
    assert all(
        isinstance(share["amount"], str)
        for row in rows
        for share in row.get("shares", [])
    )

    rebuilt = LedgerService(tmp_path / "fresh")
    for row in rows:
        if row["type"] == "legacy_issue":
            rebuilt.ingest_legacy_records([row])
        else:
            rebuilt.ingest_events([row])
    assert rebuilt.reopen().positions == expected
