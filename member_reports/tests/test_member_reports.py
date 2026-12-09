"""Behavioral tests for the member monthly report migration semantics."""

from datetime import date, datetime

import pytest

from member_reports import (
    Bookmark,
    FactStore,
    IdentityRegistry,
    Migration,
    PositionFact,
    ReportService,
    month_end,
)

OCTOBER = "2026-10"
ISSUED_AT = datetime(2026, 11, 1, 9, 0, 0)
MIGRATION_TIME = datetime(2026, 11, 20, 9, 0, 0)


def make_service(roster=(("07", "alpha"), ("11", "alpha"), ("23", "beta"))):
    service = ReportService()
    service.issue_monthly(OCTOBER, roster, issued_at=ISSUED_AT)
    return service


def test_month_end_business_date():
    assert month_end("2026-10") == date(2026, 10, 31)
    assert month_end("2026-02") == date(2026, 2, 28)


def test_historical_bookmark_opens_original_issuance():
    """历史书签打开原当月签发的归属、名单和分母。"""
    service = make_service()
    bookmark = service.issue_bookmark(OCTOBER)
    token = bookmark.encode()

    # Migrate: relabel 07 -> 17 and switch the month to an interim version.
    service.identities.relabel("07", "17")
    sid = service.identities.stable_id_for("17")
    service.facts.add(PositionFact.approved(sid, "beta", date(2026, 10, 31), datetime(2026, 11, 19), "sig-x"))
    migration = Migration(service, as_of=MIGRATION_TIME)
    migration.import_baseline()
    migration.commit()
    assert service.active_version(OCTOBER).kind == "interim"

    # The old bookmark still opens the originally issued version.
    restored = Bookmark.decode(token)
    page = service.open_page(restored, page_size=2)
    assert page.version_id == bookmark.version_id
    assert [e.employee_no for e in page.entries] == ["07", "11"]
    assert page.entries[0].attribution == "alpha"
    assert page.denominator == 3
    assert service.export(restored) == list(service.issuance_for(OCTOBER).entries)


def test_interim_version_bitemporal_filtering():
    """暂行版只含签发时点之前确认且对相同业务日有效的归属。"""
    service = make_service()
    sid = service.identities.stable_id_for("07")
    as_of = datetime(2026, 11, 15)
    # Confirmed before as_of, effective before month end -> visible.
    service.facts.add(PositionFact.approved(sid, "beta", date(2026, 10, 15), datetime(2026, 11, 10), "sig-1"))
    # Confirmed after as_of -> not yet visible.
    service.facts.add(PositionFact.approved(sid, "gamma", date(2026, 10, 20), datetime(2026, 12, 1), "sig-2"))
    # Effective after the business date -> not valid for that day.
    service.facts.add(PositionFact.approved(sid, "delta", date(2026, 11, 5), datetime(2026, 11, 10), "sig-3"))
    interim = service.issue_interim(OCTOBER, as_of=as_of)
    assert interim.attribution_of("07") == "beta"
    # Once the later confirmation is before the issuance moment it wins.
    later = service.issue_interim(OCTOBER, as_of=datetime(2026, 12, 2))
    assert later.attribution_of("07") == "gamma"


def test_relabel_alone_does_not_increase_diff():
    """仅把 07 显示成 17 不增差异人数。"""
    service = make_service()
    service.identities.relabel("07", "17")
    sid = service.identities.stable_id_for("17")
    service.facts.add(PositionFact.approved(sid, "alpha", date(2026, 10, 31), MIGRATION_TIME, "sig-r"))
    assert service.diff_count(OCTOBER, as_of=MIGRATION_TIME) == 0
    interim = service.issue_interim(OCTOBER, as_of=MIGRATION_TIME)
    assert "17" in interim.roster
    assert "07" not in interim.roster


def test_backdated_late_approval_adds_one():
    """晚到审批确认为上月底就调组后，差异人数增加一名。"""
    service = make_service()
    service.identities.relabel("07", "17")
    sid = service.identities.stable_id_for("17")
    # Same attribution as issued: relabel only, no diff.
    service.facts.add(PositionFact.approved(sid, "alpha", date(2026, 10, 31), datetime(2026, 11, 10), "sig-r"))
    assert service.diff_count(OCTOBER, as_of=MIGRATION_TIME) == 0
    # Late approval, confirmed after issuance, effective at last month end.
    service.facts.add(PositionFact.approved(sid, "beta", date(2026, 10, 31), datetime(2026, 11, 18), "sig-late"))
    assert service.diff_count(OCTOBER, as_of=MIGRATION_TIME) == 1


def test_pending_materials_queryable_but_excluded():
    """已收到但待签的补件独立可查，不计入差异。"""
    service = make_service()
    sid = service.identities.stable_id_for("11")
    service.facts.add(PositionFact.pending(sid, "gamma", date(2026, 10, 31), "sig-pending", received_at=MIGRATION_TIME))
    assert service.diff_count(OCTOBER, as_of=MIGRATION_TIME) == 0
    pending = service.pending_materials()
    assert [f.signature for f in pending] == ["sig-pending"]
    interim = service.issue_interim(OCTOBER, as_of=MIGRATION_TIME)
    assert interim.attribution_of("11") is None
    # Once the supplement is approved it becomes visible and counts.
    service.facts.approve("sig-pending", confirmed_at=datetime(2026, 11, 21))
    assert service.pending_materials() == []
    assert service.diff_count(OCTOBER, as_of=datetime(2026, 11, 22)) == 1


def test_interrupted_migration_keeps_complete_old_version():
    """迁移中断时完整的旧版仍然可用。"""
    service = make_service()
    bookmark = service.issue_bookmark(OCTOBER)
    migration = Migration(service, as_of=MIGRATION_TIME)
    migration.import_baseline()
    migration.abort()

    active = service.active_version(OCTOBER)
    assert active.kind == "monthly-issuance"
    assert active.denominator == 3
    page = service.open_page(bookmark, page_size=100)
    assert page.entries == active.entries
    with pytest.raises(RuntimeError):
        migration.commit()


def test_open_pages_and_exports_stay_pinned_across_switchover():
    """切换时已打开的历史页、其后页和导出维持同一版。"""
    roster = [("%02d" % i, "alpha" if i % 2 else "beta") for i in range(1, 8)]
    service = make_service(roster)
    bookmark = service.issue_bookmark(OCTOBER)
    first = service.open_page(bookmark, page_size=3)
    assert first.next_bookmark is not None

    # Switch the month to an interim version mid-session: an approved
    # supplement makes the migration re-read and switch this month.
    service.identities.relabel("01", "99")
    sid_02 = service.identities.stable_id_for("02")
    service.facts.add(PositionFact.approved(sid_02, "gamma", date(2026, 10, 31), datetime(2026, 11, 18), "sig-sw"))
    migration = Migration(service, as_of=MIGRATION_TIME)
    migration.import_baseline()
    migration.commit()
    assert service.active_version(OCTOBER).kind == "interim"

    # Follow-on pages from the already-open bookmark keep the old version.
    second = service.open_page(first.next_bookmark, page_size=3)
    assert second.version_id == bookmark.version_id
    assert [e.employee_no for e in second.entries] == ["04", "05", "06"]
    assert second.denominator == 7
    # Export from the old bookmark is the original roster.
    assert [e.employee_no for e in service.export(bookmark)] == ["%02d" % i for i in range(1, 8)]
    # New bookmarks see the interim version with the relabeled number.
    new_page = service.open_page(service.issue_bookmark(OCTOBER), page_size=100)
    assert "99" in [e.employee_no for e in new_page.entries]
    assert "01" not in [e.employee_no for e in new_page.entries]


def test_duplicate_position_signature_adds_no_person():
    """重复的岗位签不增加独立人员。"""
    facts = FactStore()
    registry = IdentityRegistry()
    sid = registry.register("07")
    assert facts.add(PositionFact.approved(sid, "alpha", date(2026, 10, 31), MIGRATION_TIME, "sig-dup"))
    assert not facts.add(PositionFact.approved(sid, "alpha", date(2026, 10, 31), MIGRATION_TIME, "sig-dup"))
    service = ReportService(identities=registry, facts=facts)
    interim = service.issue_interim(OCTOBER, as_of=MIGRATION_TIME)
    assert interim.roster == ["07"]
    assert interim.denominator == 1


def test_diff_counts_stable_employees_once():
    """差异人数按稳定员工计：改号又调组只算一名。"""
    service = make_service()
    service.identities.relabel("07", "17")
    sid = service.identities.stable_id_for("17")
    service.facts.add(PositionFact.approved(sid, "beta", date(2026, 10, 31), MIGRATION_TIME, "sig-c"))
    assert service.diff_count(OCTOBER, as_of=MIGRATION_TIME) == 1


def test_incremental_reread_below_quarter_of_full_archive():
    """十万历史人员只有一个月发生核准补件时，再读范围低于全档的四分之一。"""
    service = ReportService()
    months = ["2025-%02d" % m for m in range(1, 13)]
    per_month = 8_334
    for index, month in enumerate(months):
        entries = [("%06d" % (index * per_month + i), "alpha") for i in range(per_month)]
        service.issue_monthly(month, entries, issued_at=datetime(2025, index + 1, 28, 12))
    total = sum(service.issuance_for(m).denominator for m in months)
    assert total == 100_008  # 十万历史人员

    # Only one month has an approved supplement.
    some_no = "%06d" % 0
    sid = service.identities.stable_id_for(some_no)
    service.facts.add(PositionFact.approved(sid, "beta", date(2025, 1, 31), datetime(2025, 2, 15), "sig-supp"))
    migration = Migration(service, as_of=datetime(2025, 3, 1))
    assert migration.reread_months() == ["2025-01"]
    assert migration.reread_count() == per_month
    assert migration.reread_count() < migration.full_archive_count() / 4
