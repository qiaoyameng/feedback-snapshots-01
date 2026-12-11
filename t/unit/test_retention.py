from __future__ import annotations

from dataclasses import replace
from datetime import date

from kombu.retention import evaluate, recheck, release_evidence
from kombu.retention.fixtures import LEGACY_RUNTIME, build


def scenario(tmp_path, **kwargs):
    return build(tmp_path / "evidence", **kwargs)


def decisions_by_id(plan):
    return {item.original.original_id: item for item in plan.decisions}


def test_only_n_is_releasable_at_the_start(tmp_path):
    plan = evaluate(scenario(tmp_path))
    decisions = decisions_by_id(plan)

    assert decisions["N-original"].releasable is True
    assert decisions["M-original"].releasable is False
    assert plan.batch.released == ["N-original"]
    assert plan.batch.held == ["M-original"]
    assert plan.batch.freed_bytes == 1024


def test_two_acks_do_not_release_m(tmp_path):
    plan = evaluate(scenario(tmp_path))
    m = decisions_by_id(plan)["M-original"]

    assert [ack.consumer for ack in m.original.acks] == [
        "finance", "quality"]
    assert m.releasable is False
    assert any(
        "quality-legacy-v1" in blocker for blocker in m.blockers)


def test_release_basis_appears_only_after_legacy_quality_is_readable(
    tmp_path,
):
    before = release_evidence(scenario(tmp_path), "M-original")
    assert before["releasable"] is False
    assert before["decision"] == "hold"

    restored = release_evidence(
        scenario(tmp_path / "restored", quality_legacy_full=True),
        "M-original",
    )
    assert restored["releasable"] is True
    assert restored["decision"] == "release"
    basis = "\n".join(restored["basis"])
    assert "finance-history-2024.11" in basis
    assert "finance-input@2024.11" in basis
    assert "quality-legacy-v1" in basis
    assert "quality-current-2026.12" in basis

    quality = next(
        item for item in restored["obligations"]
        if item["version"] == "quality-legacy-v1")
    assert quality["satisfied"] is True
    assert quality["read_back"][0]["output"]["status"] == "ok"
    assert quality["read_back"][0]["output"]["contract_id"] == (
        "quality-report-legacy-v1")


def test_current_products_do_not_hide_versions_still_in_retention(tmp_path):
    evidence = release_evidence(scenario(tmp_path), "M-original")
    reasons = {
        (item["artifact"], item["version"]): item
        for item in evidence["obligations"]
    }

    # The current finance and quality products both open, but that is not
    # enough while the earlier versions are still inside retention.
    assert reasons[("M", "finance-current-2026.12")]["satisfied"] is True
    assert reasons[("M", "quality-current-2026.12")]["satisfied"] is True
    assert reasons[("M", "finance-history-2024.11")]["satisfied"] is True
    assert reasons[("M", "quality-legacy-v1")]["satisfied"] is False


def test_partial_copy_keeps_the_original_needed(tmp_path):
    plan = evaluate(scenario(tmp_path, partial_quality=True))
    m = decisions_by_id(plan)["M-original"]

    assert m.releasable is False
    quality = next(
        item for item in m.obligations
        if item.version == "quality-current-2026.12")
    assert quality.satisfied is False
    assert quality.candidates[0].output.status == "partial"
    assert quality.candidates[0].state == "partial"


def test_runtime_rollback_finds_the_originals_still_needed(tmp_path):
    plan = evaluate(scenario(tmp_path), runtime=LEGACY_RUNTIME)
    decisions = decisions_by_id(plan)

    assert decisions["M-original"].releasable is False
    assert decisions["N-original"].releasable is False
    assert set(plan.batch.held) == {"M-original", "N-original"}

    blocked = {
        item.version
        for item in decisions["M-original"].obligations
        if not item.satisfied
    }
    assert "finance-current-2026.12" in blocked
    assert "quality-current-2026.12" in blocked


def test_mixed_copy_serves_old_finance_and_new_quality_separately(tmp_path):
    plan = evaluate(scenario(tmp_path, quality_legacy_full=True))
    m = decisions_by_id(plan)["M-original"]
    mixed = {
        item.version: item
        for item in m.obligations
        if any(
            evidence.bundle_id == "mixed-bundle"
            for evidence in item.candidates
        )
    }

    assert mixed["finance-history-2024.11"].satisfied is True
    assert mixed["quality-current-2026.12"].satisfied is True
    assert m.releasable is True


def test_openable_current_products_do_not_cover_earlier_finance(tmp_path):
    plan = evaluate(scenario(
        tmp_path,
        quality_legacy_full=True,
        finance_history_missing=True,
    ))
    m = decisions_by_id(plan)["M-original"]

    assert m.releasable is False
    finance = next(
        item for item in m.obligations
        if item.version == "finance-history-2024.11")
    assert finance.satisfied is False
    assert finance.candidates[0].output.status == "wrong-format"
    current = next(
        item for item in m.obligations
        if item.version == "finance-current-2026.12")
    assert current.satisfied is True


def test_finance_history_without_a_valid_input_copy_holds_m(tmp_path):
    plan = evaluate(scenario(
        tmp_path, quality_legacy_full=True, finance_input_missing=True))
    m = decisions_by_id(plan)["M-original"]

    assert m.releasable is False
    finance = next(
        item for item in m.obligations
        if item.version == "finance-history-2024.11")
    assert finance.satisfied is False
    assert finance.candidates[0].output.accepted is True
    assert finance.candidates[0].input.status == "wrong-format"


def test_capacity_batch_releases_only_evidenced_originals(tmp_path):
    plan = evaluate(
        scenario(tmp_path, quality_legacy_full=True), capacity_bytes=2048)

    assert plan.batch.released == ["N-original"]
    assert plan.batch.deferred_capacity == ["M-original"]
    assert plan.batch.freed_bytes == 1024
    assert plan.batch.unused_bytes == 1024
    impact = plan.batch.impacts["M-original"][0]
    assert "capacity deferred" in impact
    assert "no version is lost" in impact


def test_held_batch_names_the_versions_still_needing_the_original(tmp_path):
    plan = evaluate(scenario(tmp_path), capacity_bytes=512)

    assert "M-original" in plan.batch.held
    assert "N-original" in plan.batch.deferred_capacity
    assert plan.batch.missing_originals == {
        "M-original": ["M@quality-legacy-v1"],
    }
    assert plan.batch.dependencies == {
        "N-original": ["N@daily-report-2026.12"],
    }


def test_recheck_keeps_same_named_control_visible(tmp_path):
    report = recheck(scenario(tmp_path))
    legacy = next(
        item for item in report.versions
        if item.version == "quality-legacy-v1")

    assert legacy.in_retention is True
    assert legacy.reconstructable is False
    assert legacy.controls
    control = legacy.controls[0]
    assert control.member_id == "quality-same-name-control"
    assert control.output.status == "wrong-format"
    assert control.output.accepted is False
    assert "legacy-v1" in control.output.error


def test_recheck_confirms_every_version_after_restore(tmp_path):
    report = recheck(scenario(tmp_path, quality_legacy_full=True))
    states = {
        (item.artifact, item.version): item.reconstructable
        for item in report.versions
    }

    assert states[("M", "finance-history-2024.11")] is True
    assert states[("M", "quality-legacy-v1")] is True
    assert states[("M", "quality-current-2026.12")] is True
    assert states[("N", "daily-report-2026.12")] is True


def test_expired_versions_do_not_hold_the_original(tmp_path):
    base = scenario(tmp_path)
    originals = []
    for original in base.originals:
        obligations = tuple(
            replace(obligation, retention_until=date(2026, 1, 1))
            for obligation in original.obligations
        )
        originals.append(replace(original, obligations=obligations))
    expired = replace(base, originals=tuple(originals))
    plan = evaluate(expired)

    assert all(decision.releasable for decision in plan.decisions)


def test_missing_ack_does_not_change_a_satisfied_decision(tmp_path):
    base = scenario(tmp_path, quality_legacy_full=True)
    originals = tuple(
        replace(original, acks=())
        for original in base.originals
    )
    plan = evaluate(replace(base, originals=originals))

    assert all(decision.releasable for decision in plan.decisions)


def test_tampered_copy_is_not_a_release_basis(tmp_path):
    root = tmp_path / "evidence"
    scenario_ = build(root, quality_legacy_full=True)
    (root / "M" / "quality-report@legacy-v1").write_text(
        '{"format_tag": "quality-report/legacy-v1", "batch": "M-2025-06", '
        '"checks": {"passed": 999, "failed": 0}}',
        encoding="utf-8",
    )
    plan = evaluate(scenario_)
    m = decisions_by_id(plan)["M-original"]

    assert m.releasable is False
    legacy = next(
        item for item in m.obligations
        if item.version == "quality-legacy-v1")
    assert legacy.candidates[0].output.digest_match is False
    assert legacy.candidates[0].output.accepted is False


def test_non_independent_copy_is_not_a_release_basis(tmp_path):
    root = tmp_path / "evidence"
    scenario_ = build(root, quality_legacy_full=True)
    bundles = tuple(
        replace(
            bundle,
            members=tuple(
                replace(member, independent=False)
                if member.member_id == "quality-legacy-bundle"
                else member
                for member in bundle.members
            ),
        )
        for bundle in scenario_.bundles
    )
    plan = evaluate(replace(scenario_, bundles=bundles))

    assert decisions_by_id(plan)["M-original"].releasable is False
