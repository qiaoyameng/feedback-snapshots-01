"""配对、签收与 joblib 流水线的规则测试。"""

import time

import numpy as np
import pytest

from specimen_report import (
    Pair,
    Reading,
    ReportingPipeline,
    Side,
    WindowMaterial,
    WindowStatus,
    build_segment_report,
    find_conflicts,
    make_receipt,
    material_signature,
    remeasure_side,
    select_editions,
    two_d_covariance,
    two_d_mean,
)

P = Side.PRESSURE
T = Side.TEMPERATURE


def _reading(side, specimen, run, window, value, edition=0, approved=True):
    return Reading(
        specimen=specimen,
        run=run,
        side=side,
        window=window,
        value=value,
        edition=edition,
        approved=approved,
    )


def _both_readings(window, key, pressure, temperature, edition=0):
    specimen, run = key
    return [
        _reading(P, specimen, run, window, pressure, edition=edition),
        _reading(T, specimen, run, window, temperature, edition=edition),
    ]


def _signed_pair_receipts(window, keys, readings):
    return [
        make_receipt(window, P, keys, readings),
        make_receipt(window, T, keys, readings),
    ]


def test_pairs_never_cross_runs_under_duplicate_display_names():
    # 同一试片显示名 S1 在两个测次重复，旧报告把 r1 的温度与 r2 的压力凑对。
    readings = (
        _both_readings("w1", ("S1", "r1"), 10.0, 20.0)
        + _both_readings("w1", ("S1", "r2"), 11.0, 21.0)
    )
    receipts = _signed_pair_receipts(
        "w1", [("S1", "r1"), ("S1", "r2")], readings
    )

    report = build_segment_report(readings, receipts, windows=["w1"])
    pairs = {pair.run: pair for pair in report.window_reports["w1"].pairs}

    assert set(pairs) == {"r1", "r2"}
    assert (pairs["r1"].pressure, pairs["r1"].temperature) == (10.0, 20.0)
    assert (pairs["r2"].pressure, pairs["r2"].temperature) == (11.0, 21.0)
    assert report.window_reports["w1"].status is WindowStatus.COMPLETE


def test_missing_side_reported_per_side_and_unsigned_side_does_not_leak():
    readings = _both_readings("back", ("S1", "r1"), 10.0, 20.0)
    # 后窗只有压力侧交回，温度侧尚未签收：温度读数即使存在也不得参与配对。
    receipts = [make_receipt("back", P, [("S1", "r1")], readings)]

    report = build_segment_report(readings, receipts, windows=["back"])
    window_report = report.window_reports["back"]

    assert window_report.status is WindowStatus.PARTIAL
    assert window_report.signed_sides == frozenset({P})
    assert window_report.pairs == []
    assert window_report.missing[T] == []
    assert window_report.missing[P] == []
    assert report.publishable_windows == ["back"]
    assert report.mean is None and report.covariance is None


def test_scope_mismatch_between_sides_lists_missing_keys():
    keys = [("S1", "r1"), ("S2", "r1")]
    readings = _both_readings("w1", ("S1", "r1"), 1.0, 2.0) + _both_readings(
        "w1", ("S2", "r1"), 3.0, 4.0
    )
    receipts = [
        make_receipt("w1", P, keys, readings),
        make_receipt("w1", T, [("S1", "r1")], readings),
    ]

    report = build_segment_report(readings, receipts, windows=["w1"])
    window_report = report.window_reports["w1"]

    assert window_report.status is WindowStatus.PARTIAL
    assert window_report.missing[T] == [("S2", "r1")]
    assert [pair.specimen for pair in window_report.pairs] == ["S1"]


def test_two_dimensional_mean_and_population_covariance_from_valid_pairs_only():
    pairs = [
        Pair("S1", "r1", "w1", 1.0, 2.0, 0, 0),
        Pair("S2", "r1", "w1", 3.0, 4.0, 0, 0),
        Pair("S3", "r1", "w1", 5.0, 6.0, 0, 0),
    ]

    np.testing.assert_allclose(two_d_mean(pairs), [3.0, 4.0])
    np.testing.assert_allclose(
        two_d_covariance(pairs), [[4.0, 4.0], [4.0, 4.0]]
    )
    assert two_d_covariance(pairs[:1]) is None
    assert two_d_mean([]) is None


def test_same_edition_conflict_is_pending_and_blocks_pairing():
    readings = [
        _reading(P, "S1", "r1", "w1", 10.0, edition=0),
        _reading(P, "S1", "r1", "w1", 10.5, edition=0),
        _reading(T, "S1", "r1", "w1", 20.0, edition=0),
    ]
    conflicts = find_conflicts(readings)
    assert len(conflicts) == 1
    assert conflicts[0].values == (10.0, 10.5)

    receipts = _signed_pair_receipts("w1", [("S1", "r1")], readings)
    report = build_segment_report(readings, receipts, windows=["w1"])
    window_report = report.window_reports["w1"]

    assert window_report.status is WindowStatus.PARTIAL
    assert window_report.pairs == []
    assert window_report.missing[P] == [("S1", "r1")]
    assert len(window_report.conflicts) == 1


def test_approved_higher_edition_remeasure_changes_only_its_side():
    readings = [
        _reading(P, "S1", "r1", "w1", 10.0, edition=0),
        _reading(P, "S1", "r1", "w1", 10.5, edition=0),
        _reading(T, "S1", "r1", "w1", 20.0, edition=0),
    ]
    # 获准补测：压力侧版次 1，温度侧材料原样保留。
    readings.append(_reading(P, "S1", "r1", "w1", 11.0, edition=1))
    conflicts = find_conflicts(readings)

    selected = select_editions(readings, conflicts)
    assert selected[("w1", P, ("S1", "r1"))] == 1
    assert selected[("w1", T, ("S1", "r1"))] == 0

    receipts = _signed_pair_receipts("w1", [("S1", "r1")], readings)
    report = build_segment_report(readings, receipts, windows=["w1"])
    window_report = report.window_reports["w1"]

    assert window_report.status is WindowStatus.COMPLETE
    pair = window_report.pairs[0]
    assert (pair.pressure, pair.temperature) == (11.0, 20.0)
    assert (pair.pressure_edition, pair.temperature_edition) == (1, 0)
    # 旧版冲突已被更高版次取代，不再阻塞该窗。
    assert window_report.conflicts == []


def test_unapproved_remeasure_is_never_selected():
    readings = [
        _reading(P, "S1", "r1", "w1", 10.0, edition=0),
        _reading(P, "S1", "r1", "w1", 99.0, edition=1, approved=False),
        _reading(T, "S1", "r1", "w1", 20.0, edition=0),
    ]
    conflicts = find_conflicts(readings)
    selected = select_editions(readings, conflicts)
    assert selected[("w1", P, ("S1", "r1"))] == 0


def test_stale_receipt_edition_is_treated_as_missing():
    readings = [
        _reading(P, "S1", "r1", "w1", 10.0, edition=0),
        _reading(P, "S1", "r1", "w1", 11.0, edition=1),
        _reading(T, "S1", "r1", "w1", 20.0, edition=0),
    ]
    pressure_receipt = make_receipt("w1", P, [("S1", "r1")], readings)
    # 签收记录仍钉在旧版次 0，与当前可用版次不同版。
    stale_receipt = type(pressure_receipt)(
        window="w1",
        side=P,
        items=pressure_receipt.items,
        editions={("S1", "r1"): 0},
    )
    temp_receipt = make_receipt("w1", T, [("S1", "r1")], readings)

    report = build_segment_report(
        readings, [stale_receipt, temp_receipt], windows=["w1"]
    )
    window_report = report.window_reports["w1"]
    assert window_report.pairs == []
    assert window_report.missing[P] == [("S1", "r1")]


def test_completed_front_window_publishes_while_back_window_stays_open():
    front = _both_readings("front", ("S1", "r1"), 1.0, 2.0)
    back = _both_readings("back", ("S2", "r1"), 3.0, 4.0)
    readings = front + back
    # 后窗两侧都未签收：不构造任何后窗签收记录。
    receipts = _signed_pair_receipts("front", [("S1", "r1")], readings)

    report = build_segment_report(readings, receipts, windows=["front", "back"])

    assert report.window_reports["front"].status is WindowStatus.COMPLETE
    assert report.window_reports["back"].status is WindowStatus.OPEN
    assert report.publishable_windows == ["front"]
    pair = report.get_pair("front", "S1", "r1")
    assert (pair.pressure, pair.temperature) == (1.0, 2.0)


def _demo_materials():
    front_readings = _both_readings("front", ("S1", "r1"), 1.0, 2.0)
    back_readings = _both_readings("back", ("S2", "r1"), 3.0, 4.0)
    readings = front_readings + back_readings
    front_material = WindowMaterial(
        window="front",
        readings=tuple(front_readings),
        receipts=tuple(
            _signed_pair_receipts("front", [("S1", "r1")], readings)
        ),
    )
    back_material = WindowMaterial(
        window="back",
        readings=tuple(back_readings),
        receipts=tuple([make_receipt("back", P, [("S2", "r1")], readings)]),
    )
    return {"front": front_material, "back": back_material}


def test_pipeline_results_independent_of_slice_order(tmp_path):
    materials = _demo_materials()
    pipeline = ReportingPipeline(cache_dir=str(tmp_path), n_jobs=2)

    first = pipeline.run(materials, window_order=["front", "back"])
    shuffled = dict(materials)
    second = pipeline.run(shuffled, window_order=["back", "front"])

    assert list(first.window_reports) == ["front", "back"]
    assert list(second.window_reports) == ["back", "front"]
    for window in materials:
        left = first.window_reports[window]
        right = second.window_reports[window]
        assert left.status == right.status
        assert [(pair.pressure, pair.temperature) for pair in left.pairs] == [
            (pair.pressure, pair.temperature) for pair in right.pairs
        ]

    arrived = {
        window
        for window, _ in pipeline.iter_window_reports(list(materials.values()))
    }
    assert arrived == {"front", "back"}


def test_pipeline_caches_signed_windows_and_remeasure_invalidates_one_side(tmp_path):
    materials = _demo_materials()
    pipeline = ReportingPipeline(cache_dir=str(tmp_path), n_jobs=1)

    assert not pipeline.is_cached(materials["front"])
    pipeline.run(materials)
    assert pipeline.is_cached(materials["front"])
    assert pipeline.is_cached(materials["back"])

    # 只对前窗压力侧做获准补测并重新签收该侧：前窗签名变化，温度侧签收
    # 记录原样保留；后窗已结（单侧签收）缓存不受影响、仍可回查。
    updated_front = remeasure_side(
        materials["front"], P, "S1", "r1", value=1.5, edition=1
    )
    updated_readings = list(updated_front.readings)
    retained_temperature_receipt = next(
        receipt for receipt in materials["front"].receipts if receipt.side == T
    )
    updated_front = WindowMaterial(
        window="front",
        readings=updated_front.readings,
        receipts=tuple(
            [
                make_receipt("front", P, [("S1", "r1")], updated_readings),
                retained_temperature_receipt,
            ]
        ),
    )
    assert material_signature(updated_front) != material_signature(materials["front"])
    assert pipeline.is_cached(materials["back"])
    assert not pipeline.is_cached(updated_front)

    rerun = pipeline.run({"front": updated_front, "back": materials["back"]})
    front_pair = rerun.get_pair("front", "S1", "r1")
    assert (front_pair.pressure, front_pair.temperature) == (1.5, 2.0)
    assert front_pair.pressure_edition == 1
    assert rerun.window_reports["back"].signed_sides == frozenset({P})


def test_signed_windows_are_not_recomputed_on_review(tmp_path, monkeypatch):
    import specimen_report.pipeline as pipeline_module

    calls = []
    raw_process = pipeline_module._process_window

    def counting_process(window, signature, readings, receipts):
        calls.append(window)
        return raw_process(window, signature, readings, receipts)

    monkeypatch.setattr(pipeline_module, "_process_window", counting_process)

    materials = _demo_materials()
    pipeline = ReportingPipeline(cache_dir=str(tmp_path), n_jobs=1)
    pipeline.run(materials)
    first_pass_calls = sorted(calls)

    # 第二次回查：材料未变，底层窗解析全部命中 Memory 缓存、零重算。
    pipeline.run(materials)
    assert sorted(calls) == first_pass_calls


def test_open_window_processing_does_not_wait_on_closed_windows(tmp_path):
    materials = _demo_materials()
    pipeline = ReportingPipeline(cache_dir=str(tmp_path), n_jobs=2)
    pipeline.run(materials)

    # 已结窗口只做缓存回查；当前分片只含一个未结窗时可独立完成。
    open_material = WindowMaterial(
        window="later",
        readings=tuple(_both_readings("later", ("S9", "r1"), 9.0, 8.0)),
        receipts=(),
    )
    started = time.perf_counter()
    report = pipeline.run({"later": open_material})
    elapsed = time.perf_counter() - started

    assert report.window_reports["later"].status is WindowStatus.OPEN
    assert pipeline.is_cached(materials["front"])
    assert elapsed < 30


def test_overall_segment_statistics_only_count_valid_pairs(tmp_path):
    materials = _demo_materials()
    pipeline = ReportingPipeline(cache_dir=str(tmp_path), n_jobs=1)
    report = pipeline.run(materials)

    # 前窗 1 个配对、后窗单侧签收无配对：总体统计只来自有效配对。
    np.testing.assert_allclose(report.mean, [1.0, 2.0])
    assert report.covariance is None


@pytest.mark.parametrize("n_jobs", [1, 2])
def test_pipeline_matches_reference_engine(tmp_path, n_jobs):
    materials = _demo_materials()
    pipeline = ReportingPipeline(cache_dir=str(tmp_path), n_jobs=n_jobs)
    report = pipeline.run(materials)

    readings = [
        reading
        for material in materials.values()
        for reading in material.readings
    ]
    receipts = [
        receipt
        for material in materials.values()
        for receipt in material.receipts
    ]
    reference = build_segment_report(readings, receipts, windows=["front", "back"])

    for window in materials:
        got = report.window_reports[window]
        expected = reference.window_reports[window]
        assert got.status is expected.status
        assert got.signed_sides == expected.signed_sides
        assert got.missing == expected.missing
