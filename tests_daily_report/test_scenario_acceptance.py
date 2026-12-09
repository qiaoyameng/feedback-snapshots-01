"""The narrative scenario must pass every invariant from the task brief."""

from __future__ import annotations

from daily_report.scenario import (
    DAY_A,
    DAY_B,
    DEVICE,
    run_narrative_acceptance,
)


def test_narrative_acceptance_all_checks_pass() -> None:
    report = run_narrative_acceptance()
    failed = [check for check in report["checks"] if not check["passed"]]
    assert report["ok"], f"failed checks: {failed}"
    assert len(report["checks"]) >= 18


def test_narrative_versions_are_distinct_and_immutable(narrative) -> None:
    assert narrative.v1.version_id != narrative.v2.version_id != narrative.v3.version_id
    assert narrative.v1.revision_id == "rev-baseline"
    assert narrative.v2.revision_id == "rev-crossday-c2"
    # The cross-day version carries exactly the two day accounts.
    assert {a.shift_date for a in narrative.v2.accounts} == {DAY_A.isoformat(), DAY_B.isoformat()}
    # Signed documents are stored immutable: re-inserting the same id fails.
    import pytest

    with pytest.raises(ValueError):
        narrative.store.insert_version(narrative.v2)


def test_late_old_supplement_does_not_move_head_or_grid(narrative) -> None:
    assert narrative.late_intake.stale_relative_to_head is True
    assert narrative.head_after_c1_intake == narrative.v2.version_id
    # The current head after the builder's explicit v3 signing is v3, whose
    # grid is cell-identical to v2 (the late doc changed nothing effective).
    current = narrative.service.current_version()
    assert current.version_id == narrative.v3.version_id
    v2_cells = {a.key: a.to_cell_dict() for a in narrative.v2.accounts}
    v3_cells = {a.key: a.to_cell_dict() for a in narrative.v3.accounts}
    assert v2_cells == v3_cells


def test_reopen_each_signed_version_independently(narrative) -> None:
    assert narrative.draft_v1.base_version_id == narrative.v1.version_id
    assert narrative.draft_v2.base_version_id == narrative.v2.version_id
    assert narrative.draft_v1.draft_id != narrative.draft_v2.draft_id
    a1 = narrative.draft_v1.cells[(DEVICE, DAY_A.isoformat())]
    a2 = narrative.draft_v2.cells[(DEVICE, DAY_A.isoformat())]
    assert a1.covered_ms == 11 * 3600 * 1000
    assert a2.covered_ms == 13 * 3600 * 1000
    # Editing one draft does not affect the other or the signed versions.
    narrative.draft_v1.cells.pop((DEVICE, DAY_B.isoformat()))
    assert (DEVICE, DAY_B.isoformat()) in narrative.draft_v2.cells
    assert narrative.service.get_version(narrative.v1.version_id) is narrative.v1
