import json
from pathlib import Path

import pytest

from settlement import Ledger, SourceEvent, SourceEventError
from settlement.scenario import build_crash_recovery_ledger, build_reference_ledger


def test_published_totals_are_twelve_five_eight():
    ledger = build_reference_ledger()
    assert [report.overall_total for report in ledger.closes()[:3]] == [12, 5, 8]
    assert ledger.latest().overall_total == 0


def test_complete_manifest_retracts_absent_account():
    ledger = build_reference_ledger()
    second = ledger.close(2)
    assert [(line.region, line.account, line.quantity) for line in second.lines] == [
        ("south", "B", 5)
    ]
    proof = second.coverage[0]
    assert proof.source_region == "north"
    assert proof.covered_accounts == ()
    assert proof.observed_accounts == ("A",)
    assert proof.proven_absent == ("A",)


def test_correction_uses_revision_not_business_day():
    ledger = build_reference_ledger()
    third = ledger.close(3)
    assert [(state.account, state.quantity) for state in third.balances] == [
        ("B", 8)
    ]
    state = third.balances[0]
    assert state.adopted_source_revision == 10
    assert state.adopted_business_day == 9
    assert third.source_positions[1].position == 2


def test_misowned_withdrawal_cannot_reduce_south_balance():
    ledger = build_reference_ledger()
    final = ledger.latest()
    north = [
        item
        for item in final.withdrawal_decisions
        if item.source_region == "north"
    ]
    assert len(north) == 1
    assert north[0].eligible is False
    assert north[0].applied is False
    assert north[0].reason == "issuer is not the owning region"


def test_authorized_withdrawal_applies_once():
    ledger = build_reference_ledger()
    final = ledger.latest()
    south = [
        item
        for item in final.withdrawal_decisions
        if item.source_region == "south"
    ]
    assert len(south) == 1
    assert south[0].eligible is True
    assert south[0].applied is True
    assert [(state.account, state.quantity) for state in final.balances] == [
        ("B", 0)
    ]
    balance = final.balances[0]
    assert balance.adopted_source_revision == 10
    assert balance.withdrawal_source_revision == 12
    assert balance.withdrawal_source_position == 5


def test_late_stale_correction_does_not_resurrect():
    ledger = build_reference_ledger()
    final = ledger.latest()
    stale = [
        item
        for item in final.decisions
        if item["source_region"] == "south"
        and item["source_position"] == 4
    ]
    assert len(stale) == 1
    assert stale[0]["decision"] == "ignored"
    assert stale[0]["reason"] == "older source revision cannot resurrect a balance"
    assert [(state.account, state.quantity) for state in final.balances] == [
        ("B", 0)
    ]


def test_source_gap_is_rejected_and_cursor_unchanged():
    ledger = Ledger()
    ledger.ingest(
        SourceEvent("north", 1, 1, "balance", 5, account="A", quantity=7)
    )
    with pytest.raises(SourceEventError, match="source gap"):
        ledger.ingest(
            SourceEvent("north", 3, 3, "balance", 5, account="C", quantity=1)
        )
    report = ledger.publish()
    assert [(item.region, item.position) for item in report.source_positions] == [
        ("north", 1)
    ]


def test_duplicate_position_is_idempotent_but_conflict_is_rejected():
    ledger = Ledger()
    event = SourceEvent("north", 1, 1, "balance", 5, account="A", quantity=7)
    first = ledger.ingest(event)
    second = ledger.ingest(event)
    assert first.status == "accepted"
    assert second.status == "duplicate"
    with pytest.raises(SourceEventError, match="different payload"):
        ledger.ingest(
            SourceEvent("north", 1, 1, "balance", 5, account="A", quantity=9)
        )
    assert ledger.publish().overall_total == 7


def test_crash_after_post_before_confirm_publishes_one_new_close(tmp_path):
    result = build_crash_recovery_ledger(tmp_path / "crash.db")
    assert result["before_closes"] == 2
    assert result["after_closes"] == 3
    report = result["report"]
    assert report.seq == 3
    assert report.overall_total == 8
    assert [(state.account, state.quantity) for state in report.balances] == [
        ("B", 8)
    ]
    south = [
        position
        for position in report.source_positions
        if position.region == "south"
    ][0]
    assert south.position == 2
    assert south.confirmed_position == 2


def test_repeated_recovery_publish_does_not_duplicate_close(tmp_path):
    result = build_crash_recovery_ledger(tmp_path / "crash.db")
    ledger = result["ledger"]
    before = len(ledger.closes())
    ledger.publish()
    ledger.publish()
    assert len(ledger.closes()) == before


def test_receipt_resume_positions_match_close_and_replay(tmp_path):
    ledger = build_reference_ledger(tmp_path / "reference.db")
    receipt = ledger.receipt(3)
    assert receipt.through_seq == 3
    assert receipt.resume["north"]["after_source_position"] == 2
    assert receipt.resume["north"]["next_source_position"] == 3
    assert receipt.resume["south"]["after_source_position"] == 2
    assert receipt.resume["south"]["next_source_position"] == 3
    assert receipt.resume["south"]["adopted_source_revision"] == 10

    data = receipt.as_dict()
    assert data["order"][0]["region"] == "north"
    assert data["order"][1]["region"] == "south"
    assert len(data["order"][0]["position_digest"]) == 64


def test_formal_artifacts_round_trip(tmp_path):
    from settlement.report import export_reference

    ledger = build_reference_ledger()
    summary = export_reference(ledger, tmp_path)
    assert summary["reconciliation_totals"] == [12, 5, 8]
    assert summary["published_totals"] == [12, 5, 8, 0]
    for seq in range(1, 5):
        payload = json.loads((tmp_path / f"close-{seq:03d}.json").read_text())
        assert payload["seq"] == seq
        assert payload["digest"] == summary["close_digests"][seq]
        assert payload["totals"]["overall"] == summary["published_totals"][seq - 1]
    handoff = json.loads((tmp_path / "handoff.json").read_text())
    assert handoff["through_seq"] == 4
    assert handoff["resume"]["south"]["after_source_position"] == 5
    assert (tmp_path / "handoff.md").read_text().startswith(
        "# Handoff receipt"
    )


def test_ledger_verify_reports_all_checks_pass():
    ledger = build_reference_ledger()
    failures = [check for check in ledger.verify() if not check["ok"]]
    assert failures == []


def test_stale_resend_cannot_recreate_withdrawn_balance():
    ledger = Ledger()
    ledger.ingest(SourceEvent("south", 1, 9, "balance", 28, account="B", quantity=5))
    ledger.publish()
    ledger.ingest(SourceEvent("south", 2, 10, "balance", 9, account="B", quantity=8))
    ledger.publish()
    ledger.ingest(
        SourceEvent(
            "south",
            3,
            12,
            "withdrawal",
            9,
            account="B",
            quantity=8,
            issued_region="south",
            ticket_ref="S-WD-001",
        )
    )
    ledger.publish()
    ledger.ingest(SourceEvent("south", 4, 9, "balance", 9, account="B", quantity=5))
    report = ledger.publish()
    assert [(state.account, state.quantity) for state in report.balances] == [
        ("B", 0)
    ]
    last = report.decisions[-1]
    assert last["decision"] == "ignored"
    assert last["reason"] == "older source revision cannot resurrect a balance"


def test_manifest_covers_only_its_scope():
    ledger = Ledger()
    ledger.ingest(SourceEvent("north", 1, 1, "balance", 5, account="A", quantity=7))
    ledger.ingest(SourceEvent("north", 2, 2, "balance", 5, account="C", quantity=3))
    ledger.publish()
    ledger.ingest(
        SourceEvent("north", 3, 3, "manifest", 5, covered_accounts=("A", "C"))
    )
    report = ledger.publish()
    assert [(line.account, line.quantity) for line in report.lines] == [
        ("A", 7),
        ("C", 3),
    ]
    assert report.coverage[-1].proven_absent == ()


def test_withdrawal_requires_the_owning_region_as_issuer_and_stream():
    ledger = Ledger()
    ledger.ingest(SourceEvent("south", 1, 9, "balance", 28, account="B", quantity=5))
    ledger.ingest(
        SourceEvent(
            "north",
            1,
            1,
            "withdrawal",
            28,
            account="B",
            quantity=5,
            issued_region="north",
            ticket_ref="N-WD-001",
        )
    )
    report = ledger.publish()
    assert [(state.account, state.quantity) for state in report.balances] == [
        ("B", 5)
    ]
    decision = report.withdrawal_decisions[0]
    assert decision.eligible is False
    assert decision.applied is False
    assert decision.reason == "issuer is not the owning region"


def test_withdrawal_with_older_revision_is_ineligible():
    ledger = Ledger()
    ledger.ingest(SourceEvent("south", 1, 9, "balance", 28, account="B", quantity=5))
    ledger.ingest(SourceEvent("south", 2, 10, "balance", 9, account="B", quantity=8))
    ledger.ingest(
        SourceEvent(
            "south",
            3,
            9,
            "withdrawal",
            9,
            account="B",
            quantity=8,
            issued_region="south",
            ticket_ref="S-WD-OLD",
        )
    )
    report = ledger.publish()
    decision = report.withdrawal_decisions[0]
    assert decision.eligible is False
    assert decision.reason == "stale withdrawal revision"
    assert [(state.account, state.quantity) for state in report.balances] == [
        ("B", 8)
    ]
