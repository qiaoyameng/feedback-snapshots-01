"""Acceptance tests for the sealed-evidence order batch reconciliation.

Covers GSB1109-PERSONAL-62859: channel A lines 1/2/3 with a confirmed manual
supplement colliding with order 3, channel B completing independently, the
line-2 goods-receipt + cancellation adjudication, preservation of the manual-3
fact and batch diff evidence, per-channel batch-number gating, and the
cancel/batch swap plus old-list replay convergence.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from peewee import SqliteDatabase

import order_seal_scenario as scenario
from order_seal import (
    AccountLine,
    AccountVersion,
    BatchRelease,
    DiscrepancyRecord,
    EvidenceSeal,
    LateCorrection,
    ManualEntry,
    ManifestItem,
    OrderSealLedger,
    canonical_json,
    sha256_text,
)

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
DAY = scenario.BATCH_DATE
A = scenario.CHANNEL_A
B = scenario.CHANNEL_B


@pytest.fixture
def ledger():
    current = OrderSealLedger(SqliteDatabase(":memory:"))
    try:
        yield current
    finally:
        current.close()


def run_canonical(ledger):
    return scenario.run_narrative(ledger, swap_cancel=False)


def run_swapped(ledger):
    return scenario.run_narrative(ledger, swap_cancel=True)


def test_builtin_scenario_checks_all_pass():
    checks = scenario.run_all_checks()
    failures = [f"{name} :: {detail}" for name, ok, detail in checks if not ok]
    assert not failures, "\n".join(failures)
    assert len(checks) >= 14


def test_canonical_a_books_only_actually_receivable_lines(ledger):
    run = run_canonical(ledger)
    posted = {
        line["line_no"]: (line["source"], line["payload"])
        for line in ledger.effective_receivable_lines(A, DAY)
    }
    assert set(posted) == {1, 3}
    assert posted[1][0] == "batch"
    assert posted[1][1]["amount"] == 100
    assert posted[3][0] == "manual"
    assert posted[3][1]["amount"] == 300

    accounts = {
        account.line_no: account
        for account in AccountLine.select().where(
            (AccountLine.channel_code == A) & (AccountLine.batch_date == DAY)
        )
    }
    assert accounts[2].status == "canceled"
    assert accounts[2].source == "batch"
    assert accounts[2].payload_json == canonical_json(scenario.A_WAVE_2_ROWS[0]["payload"])
    assert accounts[3].payload_json == canonical_json(scenario.A_MANUAL_3_PAYLOAD)


def test_manual_three_fact_and_batch_diff_evidence_are_preserved(ledger):
    run = run_canonical(ledger)
    trace = ledger.trace_line(A, DAY, 3)

    assert trace["manual_entries"][0]["entry_ref"] == "A-manual-3"
    assert trace["manual_entries"][0]["confirmed"] is True
    assert trace["manual_entries"][0]["payload"]["amount"] == 300
    assert trace["staging"]["payload"]["amount"] == 350

    discrepancies = trace["discrepancies"]
    assert len(discrepancies) == 1
    record = discrepancies[0]
    assert record["manual_entry_ref"] == "A-manual-3"
    assert record["staging_seal_key"] == "seal:A-wave-2"
    assert record["manual_seal_key"] == "seal:A-manual-3"
    fields = {diff["field"]: diff for diff in record["field_diffs"]}
    assert fields["amount"]["manual"] == 300
    assert fields["amount"]["batch"] == 350
    assert fields["line"]["manual"] == scenario.A_MANUAL_3_PAYLOAD["line"]
    assert fields["line"]["batch"] == scenario.A_WAVE_2_ROWS[1]["payload"]["line"]

    manual = ManualEntry.get(ManualEntry.entry_ref == "A-manual-3")
    assert manual.confirmed is True
    assert manual.payload_json == canonical_json(scenario.A_MANUAL_3_PAYLOAD)

    versions = list(
        AccountVersion.select()
        .where(AccountVersion.account_key == f"account:{A}:{DAY}:3")
        .order_by(AccountVersion.version)
    )
    assert [version.version for version in versions] == [1]
    assert versions[0].source == "manual"
    assert versions[0].payload_json == canonical_json(scenario.A_MANUAL_3_PAYLOAD)

    seal_keys = {seal.seal_key for seal in EvidenceSeal.select()}
    assert {"seal:A-manual-3", "seal:A-wave-2"} <= seal_keys
    manual_seal = EvidenceSeal.get(EvidenceSeal.seal_key == "seal:A-manual-3")
    assert len(manual_seal.content_sha256) == 64


def test_line_two_keeps_goods_receipt_and_cancellation_decisions(ledger):
    run = run_canonical(ledger)
    trace = ledger.trace_line(A, DAY, 2)

    assert [
        (version["version"], version["status"], version["source"])
        for version in trace["versions"]
    ] == [(1, "posted", "batch"), (2, "canceled", "batch")]
    assert len(trace["goods_receipts"]) == 1
    assert trace["goods_receipts"][0]["payload"]["voucher"] == "GOODS-A-2"
    assert len(trace["cancellation_receipts"]) == 1
    assert trace["cancellation_receipts"][0]["payload"]["voucher"] == "CANCEL-A-2"
    assert trace["disposition"]["decision"] == "canceled"
    assert {
        "seal:A-wave-2",
        "seal:A-list-2",
        "seal:A-goods-2",
        "seal:A-cancel-2",
    } <= set(trace["disposition"]["evidence_seal_keys"])

    cancel_version = trace["versions"][-1]
    assert "seal:A-cancel-2" in cancel_version["evidence_seal_keys"]
    assert "seal:A-goods-2" in cancel_version["evidence_seal_keys"]


def test_channel_gate_blocks_a_until_evidence_complete_and_b_runs_independently(ledger):
    run = run_canonical(ledger)
    checkpoints = run.checkpoints

    after_wave1 = checkpoints["a_wave1"]["A"]
    assert after_wave1["visible_batch_no"] == 1
    assert after_wave1["releases"] == []
    assert [item[0] for item in after_wave1["posted_lines"]] == [1]

    after_manual = checkpoints["a_manual3"]["A"]
    assert after_manual["visible_batch_no"] == 1
    assert after_manual["releases"] == []
    assert {item[0] for item in after_manual["posted_lines"]} == {1, 3}

    at_b_complete = checkpoints["b_complete"]
    assert at_b_complete["B"]["visible_batch_no"] == 2
    assert at_b_complete["B"]["releases"] == ["release:B:2026-12-08:1"]
    assert [item[0] for item in at_b_complete["B"]["posted_lines"]] == [1, 2]
    assert at_b_complete["A"]["visible_batch_no"] == 1
    assert at_b_complete["A"]["releases"] == []

    pre_cancel = checkpoints["a_second_arrival"]["A"]
    assert pre_cancel["visible_batch_no"] == 1
    assert pre_cancel["releases"] == []
    assert pre_cancel["completion"]["ready"] is False
    assert pre_cancel["completion"]["missing_cancellation_evidence"] == [2]
    assert pre_cancel["completion"]["missing_manifest_lines"] == []

    final_a = checkpoints["a_final"]["A"]
    assert final_a["visible_batch_no"] == 2
    assert final_a["releases"] == ["release:A:2026-12-08:1"]
    final_b = checkpoints["a_final"]["B"]
    assert final_b["visible_batch_no"] == 2
    assert final_b["releases"] == ["release:B:2026-12-08:1"]

    a_release = BatchRelease.get(BatchRelease.release_key == f"release:{A}:{DAY}:1")
    scope = json.loads(a_release.scope_json)
    assert [(line["line_no"], line["decision"], line["status"], line["version"]) for line in scope["lines"]] == [
        (1, "posted_batch", "posted", 1),
        (2, "canceled", "canceled", 2),
        (3, "posted_manual", "posted", 1),
    ]
    assert scope["discrepancy_keys"] == [
        f"discrepancy:{A}:{DAY}:3:A-manual-3:seal:A-wave-2"
    ]


def test_swap_cancel_and_batch_then_replay_yield_identical_results():
    canonical = OrderSealLedger(SqliteDatabase(":memory:"))
    try:
        canonical_run = run_canonical(canonical)
        canonical_snapshot = canonical_run.snapshot()
        canonical_counts = canonical.table_counts()
    finally:
        canonical.close()

    swapped = OrderSealLedger(SqliteDatabase(":memory:"))
    try:
        swapped_run = run_swapped(swapped)
        swapped_snapshot = swapped_run.snapshot()
        assert swapped_snapshot == canonical_snapshot
        assert swapped.table_counts() == canonical_counts
    finally:
        swapped.close()

    replayed = OrderSealLedger(SqliteDatabase(":memory:"))
    try:
        replay_run = run_canonical(replayed)
        before_replay = replay_run.snapshot()
        counts_before = replayed.table_counts()
        scenario.replay_old_lists(replayed)
        assert replay_run.snapshot() == before_replay == canonical_snapshot
        assert replayed.table_counts() == counts_before

        assert replayed.visible_batch_no(A, DAY) == 2
        assert replayed.visible_batch_no(B, DAY) == 2
        assert BatchRelease.select().count() == 2
        assert DiscrepancyRecord.select().count() == 1
    finally:
        replayed.close()


def test_replay_old_lists_is_idempotent_on_one_database(ledger):
    run = run_canonical(ledger)
    snapshot_before = run.snapshot()
    counts_before = ledger.table_counts()

    scenario.replay_old_lists(ledger)
    scenario.replay_old_lists(ledger)

    assert run.snapshot() == snapshot_before
    assert ledger.table_counts() == counts_before
    assert EvidenceSeal.select().count() == len(snapshot_before["seals"])
    assert ManifestItem.select().count() == 5
    assert AccountLine.select().count() == 5


def test_plain_single_entry_remains_usable_without_batch(ledger):
    draft = ledger.create_single_entry(
        "C",
        DAY,
        order_no="SOLO-DRAFT",
        payload={"amount": 1, "note": "普通单条录入草稿"},
        entry_ref="C-solo-draft",
        confirmed=False,
        operator="clerk-zhang",
    )
    assert draft.entry_ref == "C-solo-draft"
    assert ManualEntry.get(ManualEntry.entry_ref == "C-solo-draft").confirmed is False
    assert EvidenceSeal.get(EvidenceSeal.seal_key == "seal:C-solo-draft") is not None

    entry = ledger.create_single_entry(
        "C",
        DAY,
        order_no="SOLO-1",
        line_no=7,
        payload={"amount": 42, "note": "普通单条补录"},
        entry_ref="C-solo-1",
        confirmed=True,
        operator="clerk-zhang",
    )
    assert entry.entry_ref == "C-solo-1"
    assert ManualEntry.get(ManualEntry.entry_ref == "C-solo-1").payload_json == canonical_json(
        {"amount": 42, "note": "普通单条补录"}
    )
    ledger.reconcile("C", DAY)
    posted = ledger.effective_receivable_lines("C", DAY)
    assert len(posted) == 1
    assert posted[0]["line_no"] == 7
    assert posted[0]["source"] == "manual"
    assert posted[0]["payload"]["amount"] == 42

    trace = ledger.trace_line("C", DAY, 7)
    assert trace["account"]["status"] == "posted"
    assert trace["manual_entries"][0]["entry_ref"] == "C-solo-1"
    assert {seal["kind"] for seal in trace["seals"]} == {"manual_entry"}


def test_batch_scope_is_selected_by_peewee_query(ledger):
    ledger.open_daily_batch(A, DAY, [1, 2])
    ledger.receive_batch_wave(
        A, DAY, "A-scope-wave",
        [{"line_no": 1, "order_no": "1", "payload": {"amount": 1}},
         {"line_no": 2, "order_no": "2", "payload": {"amount": 2}}],
    )
    ledger.receive_batch_wave(
        A, "2026-12-09", "A-other-day-wave",
        [{"line_no": 1, "order_no": "1", "payload": {"amount": 9}}],
    )
    ledger.receive_batch_wave(
        "C", DAY, "C-other-channel-wave",
        [{"line_no": 1, "order_no": "1", "payload": {"amount": 9}}],
    )

    select_query = ledger.staging_scope_select(A, DAY)
    sql, params = select_query.sql()
    assert 'FROM "oseal_staging_line"' in sql
    assert '"channel_code" = ?' in sql
    assert '"batch_date" = ?' in sql
    assert "A" in params
    assert DAY in params

    rows = list(select_query)
    assert {(row.channel_code, row.batch_date, row.line_no) for row in rows} == {
        (A, DAY, 1),
        (A, DAY, 2),
    }
    assert ledger.batch_scope_lines(A, DAY) == [1, 2]

    ledger.reconcile(A, DAY)
    account_lines = list(AccountLine.select().where(AccountLine.channel_code == A))
    assert {row.batch_date for row in account_lines} == {DAY}
    assert {row.line_no for row in account_lines} == {1, 2}


def test_late_correction_before_seal_applies_and_after_seal_is_quarantined(ledger):
    ledger.open_daily_batch("D", DAY, [1])
    ledger.receive_manifest("D", DAY, "D-list-1", [{"line_no": 1}])
    ledger.receive_batch_wave(
        "D", DAY, "D-wave-v1",
        [{"line_no": 1, "order_no": "1", "payload": {"amount": 100}}],
    )
    ledger.reconcile("D", DAY)
    assert ledger.effective_receivable_lines("D", DAY)[0]["payload"]["amount"] == 100

    ledger.receive_batch_wave(
        "D", DAY, "D-wave-correction",
        [{"line_no": 1, "order_no": "1", "payload": {"amount": 120}}],
    )
    ledger.reconcile("D", DAY)
    corrected = AccountLine.get(AccountLine.account_key == f"account:D:{DAY}:1")
    assert corrected.current_version == 2
    assert json.loads(corrected.payload_json)["amount"] == 120

    release_d = ledger.advance_if_complete("D", DAY)
    assert release_d is not None
    released_scope = json.loads(release_d.scope_json)
    assert released_scope["lines"][0]["payload_sha256"] == sha256_text(
        canonical_json({"amount": 120})
    )

    ledger.receive_batch_wave(
        "D", DAY, "D-wave-after-seal",
        [{"line_no": 1, "order_no": "1", "payload": {"amount": 150}}],
    )
    ledger.reconcile("D", DAY)
    frozen = AccountLine.get(AccountLine.account_key == f"account:D:{DAY}:1")
    assert frozen.status == "posted"
    assert frozen.current_version == 2
    assert json.loads(frozen.payload_json)["amount"] == 120
    assert frozen.frozen_release_key == f"release:D:{DAY}:1"

    corrections = list(LateCorrection.select())
    assert len(corrections) == 1
    correction = corrections[0]
    amount_diff = next(
        diff for diff in json.loads(correction.field_diffs_json) if diff["field"] == "amount"
    )
    assert amount_diff["manual"] == 120
    assert amount_diff["batch"] == 150
    assert correction.status == "quarantined_after_seal"


def test_trace_chain_follows_seals_to_account_versions(ledger):
    run = run_canonical(ledger)
    trace = ledger.trace_line(A, DAY, 1)
    assert trace["account"]["status"] == "posted"
    assert trace["account"]["source"] == "batch"
    kinds = {seal["kind"] for seal in trace["seals"]}
    assert {"batch_wave", "manifest"} <= kinds
    assert all(len(seal["content_sha256"]) == 64 for seal in trace["seals"])

    referenced = set()
    for version in trace["versions"]:
        referenced.update(version["evidence_seal_keys"])
    for key in referenced:
        assert EvidenceSeal.get(EvidenceSeal.seal_key == key) is not None


def test_cli_scenario_entry_point_runs_and_exits_zero():
    completed = subprocess.run(
        [sys.executable, str(WORKSPACE_ROOT / "order_seal_cli.py")],
        cwd=str(WORKSPACE_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert "14/14 scenario checks passed." in completed.stdout
    assert "[PASS] 取消与批插互换后最终快照完全一致" in completed.stdout


def test_scenario_script_direct_entry_point():
    completed = subprocess.run(
        [sys.executable, str(WORKSPACE_ROOT / "order_seal_scenario.py")],
        cwd=str(WORKSPACE_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert "scenario checks passed" in completed.stdout
