"""GSB1109-PERSONAL-62969 领域契约测试（pytest 或直接运行均可）。

运行：
    python3 -m pytest tests/test_gsb_signing_contract.py -v
    python3 tests/test_gsb_signing_contract.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gsb_signing.domain import (  # noqa: E402
    STATUS_NO_QUALIFICATION,
    STATUS_PENDING,
    STATUS_ZERO_SIGNED,
    evaluate_case,
)
from gsb_signing.scenarios import (  # noqa: E402
    build_case_r1,
    build_case_r2_move,
    build_case_r2_scope,
    build_case_r3_pending,
    build_master,
)


def _stats(bundle):
    return evaluate_case(bundle.case_id, bundle.release_id, bundle.months,
                         bundle.quals, bundle.signs, bundle.conflicts)


def test_r1_canonical_rates():
    ev = _stats(build_case_r1())
    by_month = ev.month_map()
    assert (by_month["2026-01"].numerator, by_month["2026-01"].denominator) == (1, 2)
    assert by_month["2026-01"].rate_text == "1/2"
    assert by_month["2026-02"].status == STATUS_ZERO_SIGNED
    assert (by_month["2026-02"].numerator, by_month["2026-02"].denominator) == (0, 1)
    assert by_month["2026-02"].rate_text == "0/1"
    assert by_month["2026-03"].status == STATUS_NO_QUALIFICATION
    assert by_month["2026-03"].rate_text == "—"
    assert by_month["2026-03"].rate_value is None


def test_cross_department_claims_count_one_quota():
    ev = _stats(build_case_r1())
    slot = next(s for s in ev.slots if s.qual_id == "QUAL-JAN-001" and s.month == "2026-01")
    assert len(slot.claims) == 2
    assert {c["region"] for c in slot.claims} == {"华东区域", "华西区域"}
    assert slot.winner_sign_id == "SIGN-0001"
    assert slot.counts_numerator == 1
    assert any(e["stable_id"] == "SIGN-0002" and e["kind"] == "deduped_cross_dept_claim"
              for e in ev.excluded_rows)


def test_correction_a_migrates_signing_and_exits_feb_qual():
    ev = _stats(build_case_r2_move())
    by_month = ev.month_map()
    assert by_month["2026-01"].rate_text == "0/1"
    assert by_month["2026-02"].rate_text == "1/1"
    assert by_month["2026-03"].status == STATUS_NO_QUALIFICATION
    feb_slots = [s for s in ev.slots if s.month == "2026-02" and s.qual_id == "QUAL-JAN-001"]
    assert len(feb_slots) == 1 and feb_slots[0].qual_version == 2
    assert feb_slots[0].winner_sign_id == "SIGN-0001"
    withdrawn = [q for q in build_case_r2_move().quals
                 if q.qual_id == "QUAL-FEB-001" and q.status == "approved_withdrawn"]
    assert withdrawn and withdrawn[-1].version == 2


def test_correction_b_changes_scope_range_without_migrating_signing():
    bundle = build_case_r2_scope()
    ev = _stats(bundle)
    by_month = ev.month_map()
    assert by_month["2026-01"].rate_text == "0/1"
    assert by_month["2026-02"].rate_text == "1/1"
    current = {q.qual_id: q for q in bundle.quals if q.status != "draft"}
    assert current["QUAL-JAN-001"].version == 3
    assert current["QUAL-JAN-001"].range_revision == "RANGE-V2"
    assert sorted(s.version for s in bundle.signs if s.sign_id == "SIGN-0001") == [1]
    draft = [q for q in bundle.quals if q.status == "draft"]
    assert draft and draft[0].version == 2


def test_r3_conflict_marks_pending_and_keeps_previous():
    r2 = _stats(build_case_r2_move())
    bundle = build_case_r3_pending(previous_stats={"months": r2.to_cache_dict()["months"]})
    ev = _stats(bundle)
    assert ev.release_status == "pending_review"
    assert ev.month_map()["2026-02"].status == STATUS_PENDING
    assert ev.month_map()["2026-02"].rate_text == "待核"
    assert len(ev.conflicts) == 1
    assert ev.conflicts[0]["regions"] == ["华东区域", "华西区域"]
    assert bundle.previous["release_id"] == "REL-2026-R2-MOVE"


def test_master_append_adds_april():
    ev = _stats(build_master())
    assert ev.month_map()["2026-04"].rate_text == "1/2"
    assert ev.month_map()["2026-01"].rate_text == "0/1"
    assert ev.month_map()["2026-02"].rate_text == "1/1"


def test_voided_signing_retained_and_not_counted():
    bundle = build_case_r2_move()
    ev = _stats(bundle)
    versions = sorted((s.version, s.status) for s in bundle.signs if s.sign_id == "SIGN-VOID-001")
    assert versions == [(1, "signed"), (2, "voided")]
    slot = next(s for s in ev.slots if s.qual_id == "QUAL-JAN-002" and s.month == "2026-01")
    claim = next(c for c in slot.claims if c["sign_id"] == "SIGN-VOID-001")
    assert claim["status"] == "voided"
    assert slot.counts_numerator is False
    assert ev.month_map()["2026-01"].rate_text == "0/1"
    assert any(p.paper_id == "PAPER-SIGN-VOID-001" for p in bundle.papers)


def test_duplicate_resend_does_not_change_projection():
    bundle = build_case_r2_move()
    ev_before = _stats(bundle)
    current_v2 = next(s for s in bundle.signs
                      if s.sign_id == "SIGN-0001" and s.version == 2 and s.row_kind == "official")
    bundle.signs = list(bundle.signs) + [current_v2]
    ev_after = _stats(bundle)
    assert ev_after.fingerprint == ev_before.fingerprint
    assert ev_after.month_map()["2026-02"].numerator == 1


def test_fingerprint_stable():
    bundle = build_master()
    first = _stats(bundle).fingerprint
    second = _stats(bundle).fingerprint
    assert first == second and len(first) == 64


if __name__ == "__main__":
    failures = 0
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            try:
                func()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    raise SystemExit(1 if failures else 0)
