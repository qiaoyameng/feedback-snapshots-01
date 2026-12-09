"""质检日报领域规则与 joblib 调度的端到端测试。"""

import pytest

from qc_report import (
    DailyReport,
    GroupKey,
    Measurement,
    QcReportScheduler,
    RecheckLedger,
    ReviewStatus,
    compute_report,
    consolidate,
)

APPROVED = ReviewStatus.APPROVED
REJECTED = ReviewStatus.REJECTED


def m(registration, series, model, *, rework=False, seq=0, station="main",
      status=APPROVED, note=""):
    return Measurement(
        registration=registration,
        series=series,
        model=model,
        is_rework=rework,
        sequence=seq,
        station=station,
        status=status,
        note=note,
    )


def q(registration, **kwargs):
    return m(registration, "X", "Q", **kwargs)


def p(registration, **kwargs):
    return m(registration, "X", "P", **kwargs)


def group_for(report, series, model):
    return report.series_report(series).group_for_model(model)


def labels(report, series):
    return [group.key.label for group in report.series_report(series).groups]


def test_recheck_promotes_model_and_rejection_demotes_other_model():
    # 旧档：Q 只有四条（不足五条），P 正好五条（达门槛独列）。
    old = [q(f"Q{i}") for i in range(1, 5)] + [
        p(f"P{i}", rework=(i == 3)) for i in range(1, 6)
    ]
    v1 = compute_report(
        consolidate(old),
        RecheckLedger(old).registrations(),
        version="v1",
        issued_at="t1",
    )

    x1 = v1.series_report("X")
    assert x1.standalone_models() == ("P",)
    q_group_v1 = group_for(v1, "X", "Q")
    assert q_group_v1.key.is_residual
    assert q_group_v1.denominator == 4
    assert group_for(v1, "X", "P").denominator == 5

    # 收到一条 Q 的真实补测签订 -> Q 达到五条升为独列；
    # 同时另一班把 P 的一条签退 -> P 降回剩余组。
    new = old + [
        q("Q5", seq=1, note="true recheck, signed off"),
        p("P3", seq=1, status=REJECTED, note="signed off by another shift"),
    ]
    ledger = RecheckLedger(new)
    v2 = compute_report(
        ledger.effective_records(),
        ledger.registrations(),
        version="v2",
        issued_at="t2",
    )

    x2 = v2.series_report("X")
    assert set(x2.standalone_models()) == {"Q"}
    q_group = group_for(v2, "X", "Q")
    assert q_group.standalone and q_group.denominator == 5
    p_group = group_for(v2, "X", "P")
    assert p_group.key.is_residual and p_group.denominator == 4
    # 已独列的 Q 不能再出现在剩余组。
    residual = x2.residual_group()
    assert all(not reg.startswith("Q") for reg in residual.registrations)

    # 系列总人数与有效返修只按最后获准的事实核。
    assert x2.total_samples == 9
    assert x2.total_rework == sum(
        1 for sample in ledger.effective_records() if sample.is_rework
    )
    assert sum(group.denominator for group in x2.groups) == x2.total_samples
    assert sum(group.rework_count for group in x2.groups) == x2.total_rework

    # 被签退的 P3 仍是可直查的真实原登记号，但不进任何分母。
    view = v2.find_registration("P3")
    assert view.effective is False and view.group is None
    assert "P3" in ledger.registrations()
    assert "P3" not in ledger.effective_registrations()
    assert any(item.status is REJECTED for item in ledger.history_of("P3"))


def test_explicit_zero_rework_is_still_one_sample():
    measurements = [q(f"Q{i}", rework=False) for i in range(5)]
    report = compute_report(
        consolidate(measurements),
        ["Q1", "Q2", "Q3", "Q4", "Q5"],
        version="v",
        issued_at="t",
    )
    group = report.series_report("X").group_for_model("Q")
    assert group.standalone
    assert group.denominator == 5
    assert group.rework_count == 0
    assert group.rework_rate == 0.0


def test_duplicate_intake_keeps_real_registration_and_does_not_cross_threshold():
    # 同一来件 D1 在两个站点重复入片，沿用同一真实登记号。
    measurements = [
        q("D1", station="station-a"),
        q("D1", station="station-b"),
        q("D2"),
        q("D3"),
        q("D4"),
    ]
    ledger = RecheckLedger(measurements)
    samples = ledger.effective_records()
    assert len(samples) == 4
    d1 = next(sample for sample in samples if sample.registration == "D1")
    assert d1.stations == ("station-a", "station-b")

    report = compute_report(
        samples, ledger.registrations(), version="v", issued_at="t"
    )
    # 重复入片不会把四条独立登记号凑过五条门槛。
    group = report.series_report("X").group_for_model("Q")
    assert group.key.is_residual and group.denominator == 4


def test_rejected_record_can_be_restored_by_approved_recheck():
    measurements = [
        q("R1", seq=0, status=REJECTED),
        q("R1", seq=1, rework=True, note="approved recheck restores record"),
        q("R2"),
    ]
    ledger = RecheckLedger(measurements)
    effective = ledger.effective_records()
    assert [sample.registration for sample in effective] == ["R1", "R2"]
    r1 = next(sample for sample in effective if sample.registration == "R1")
    assert r1.is_rework is True and r1.sequence == 1


def test_expanded_folded_and_direct_views_are_consistent_within_one_version():
    measurements = [q(f"Q{i}", rework=(i % 2 == 0)) for i in range(1, 6)] + [
        p(f"P{i}") for i in range(1, 4)
    ]
    ledger = RecheckLedger(measurements)
    report = compute_report(
        ledger.effective_records(),
        ledger.registrations(),
        version="v",
        issued_at="t",
    )

    x = report.series_report("X")
    # 折叠：系列合计 = 展开各组人数之和。
    assert report.series_totals()["X"] == (x.total_samples, x.total_rework)
    assert sum(group.denominator for group in x.groups) == x.total_samples

    # 直查：每个有效登记号的归属组必须能在展开行里找到且成员包含它。
    for view in report.registration_views:
        if not view.effective:
            continue
        members = report.group_members(view.series, view.group.model)
        assert view.registration in members
        assigned = x.group_for_model(view.model).key
        assert view.group == assigned
        if view.group.standalone:
            assert view.group == GroupKey(view.series, view.model)
        assert view.version == "v"

    # 独列 Q 与剩余组（P）互斥。
    q_members = set(report.group_members("X", "Q"))
    residual_members = set(x.residual_group().registrations)
    assert q_members.isdisjoint(residual_members)
    assert q_members | residual_members == set(ledger.effective_registrations())


def _build_series_inputs():
    x_old = [q(f"Q{i}") for i in range(1, 5)] + [
        p(f"P{i}") for i in range(1, 6)
    ]
    y = [m(f"Y{i}", "Y", "R", rework=(i == 2)) for i in range(1, 7)]
    return {"X": x_old, "Y": y}


@pytest.mark.parametrize("backend", ["loky", "threading"])
def test_scheduler_reuses_cache_and_never_reruns_unrelated_series(
    tmp_path, backend
):
    scheduler = QcReportScheduler(tmp_path, n_jobs=2, backend=backend)
    inputs = _build_series_inputs()

    v1, receipts1 = scheduler.publish(inputs, "v1", "t1")
    assert {r.series for r in receipts1} == {"X", "Y"}
    assert all(r.status == "computed" for r in receipts1)
    assert all(r.ledger_stage == "cache_miss" for r in receipts1)
    assert all(r.grouping_stage == "cache_miss" for r in receipts1)
    assert scheduler.receipt_for("X").backend == backend

    # 同样输入再发一版：两个系列两阶段全部命中缓存。
    _, receipts2 = scheduler.publish(inputs, "v2", "t2")
    assert all(r.status == "cache_hit" for r in receipts2)
    assert all(r.ledger_stage == "cache_hit" for r in receipts2)
    assert all(r.grouping_stage == "cache_hit" for r in receipts2)

    # 只改 X：Q 补一条真补测升独列，P 签退一条降剩余组。
    x_new = inputs["X"] + [
        q("Q5", seq=1, note="true recheck"),
        p("P3", seq=1, status=REJECTED, note="signed off"),
    ]
    new_inputs = {"X": x_new, "Y": inputs["Y"]}
    v3, receipts3 = scheduler.publish(new_inputs, "v3", "t3")

    by_series = {r.series: r for r in receipts3}
    assert by_series["X"].status == "computed"
    assert by_series["X"].ledger_stage == "cache_miss"
    assert by_series["X"].grouping_stage == "cache_miss"
    # 不相关系列 Y 不能重跑。
    assert by_series["Y"].status == "cache_hit"
    assert by_series["Y"].ledger_stage == "cache_hit"
    assert by_series["Y"].grouping_stage == "cache_hit"

    x3 = v3.series_report("X")
    assert set(x3.standalone_models()) == {"Q"}
    assert x3.group_for_model("Q").denominator == 5
    assert x3.residual_group().denominator == 4
    assert by_series["X"].denominator == x3.total_samples == 9

    # Y 的结果与分母逐版不变。
    y1 = v1.series_report("Y")
    y3 = v3.series_report("Y")
    assert y1 == y3
    assert by_series["Y"].denominator == y3.total_samples == 6


def test_scheduler_historical_cache_gap_only_recomputes_missing_series(tmp_path):
    scheduler = QcReportScheduler(tmp_path, n_jobs=2, backend="loky")
    inputs = _build_series_inputs()
    v1, _ = scheduler.publish(inputs, "v1", "t1")

    # 只改 X 后先把 X 的历史缓存项删掉，模拟缓存缺项。
    x_new = inputs["X"] + [q("Q5", seq=1, note="true recheck")]
    new_inputs = {"X": x_new, "Y": inputs["Y"]}
    scheduler.publish(new_inputs, "v2", "t2")
    scheduler.clear_series_cache("X", x_new)

    v3, receipts = scheduler.publish(new_inputs, "v3", "t3")
    by_series = {r.series: r for r in receipts}
    assert by_series["X"].status == "computed"
    assert by_series["X"].ledger_stage == "cache_miss"
    assert by_series["X"].grouping_stage == "cache_miss"
    assert by_series["Y"].status == "cache_hit"

    # force 也只影响指定系列。
    _, receipts_forced = scheduler.publish(
        new_inputs, "v4", "t4", force={"X"}
    )
    forced = {r.series: r for r in receipts_forced}
    assert forced["X"].ledger_stage == "forced"
    assert forced["X"].grouping_stage == "forced"
    assert forced["Y"].status == "cache_hit"

    # 过去签发版仍可独立查回原来的剩余组、分母与结果，不受后续缓存影响。
    old = scheduler.get_version("v1")
    assert isinstance(old, DailyReport)
    old_x = old.series_report("X")
    assert old_x.standalone_models() == ("P",)
    old_residual = old_x.residual_group()
    assert old_residual.denominator == 4
    assert set(old_residual.registrations) == {f"Q{i}" for i in range(1, 5)}
    assert old.find_registration("Q1").group.is_residual

    latest = scheduler.get_version("v3")
    assert latest.find_registration("Q5").group.standalone is True
    assert tuple(scheduler.versions()) == ("v1", "v2", "v3", "v4")
    # 同一登记号在不同版次的分组资格可以不同，但版次内处处一致。
    assert old.find_registration("Q1").version == "v1"
    assert latest.find_registration("Q1").version == "v3"
    assert old.find_registration("Q1").group != latest.find_registration("Q1").group
