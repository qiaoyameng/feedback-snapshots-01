"""gauge_shift 班次对账与版本化报告的验收测试。

每条测试对应题目叙述中的一个硬性口径：

- 8:00 值10 有效十分钟 + 值20 有效五分钟 → 确认十五分钟平均 13 又 1/3；
- 第二路同值只增加前十分钟样本 → 结果不变；
- 两分钟两源相冲 → 两分钟可在两源证据中查到并列待核；
- 停采不是零；密采站放大抓取行平均；
- 跨班区间上下两段按真实归属合计；
- 每一版透视/明细真实落盘、可独立重开、自证依据；
- 新确认只改变对应覆盖窗，旧版永远对得回自己的统计。
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import pytest

from gauge_shift import (
    Confirmation,
    InputBundle,
    RawRow,
    Reading,
    ReportStore,
    SegmentStatus,
    Shift,
    Source,
    StopInterval,
    mixed_number_zh,
    naive_row_average,
    reconcile,
    run_demo,
)
from gauge_shift.cli import main as cli_main
from gauge_shift.report import sha256_file
from gauge_shift.demo import (
    at,
    canonical_bundle,
    conflict_bundle,
    cross_shift_bundle,
    duplicate_source_bundle,
    frequency_bias_bundle,
    frequency_bias_rows,
    resolved_bundle,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 题目锚点：核心口径
# ---------------------------------------------------------------------------


def test_canonical_fifteen_minute_average_is_thirteen_and_one_third() -> None:
    result = reconcile(canonical_bundle())
    report = result.shifts[0]

    assert report.confirmed_average == Fraction(40, 3)
    assert mixed_number_zh(report.confirmed_average) == "13又1/3"
    assert report.confirmed_seconds == 15 * 60
    assert report.provable_hours == pytest.approx(0.25)
    assert report.provable_hours_exact == Fraction(1, 4)

    # 两个签认值的有效时段完整覆盖 08:00~08:15，时长加权分子 = 10*10 + 20*5（分钟）
    assert report.confirmed_integral == Fraction(200 * 60)

    # 08:15 之后是明确停采 45 分钟，单独归类，不进确认平均
    assert sum(interval.seconds for interval in report.stop_intervals) == 45 * 60
    assert report.conflict_seconds == 0
    assert report.uncovered_seconds == 0

    statuses = [(segment.start, segment.end, segment.status) for segment in report.segments]
    assert (at(8, 0), at(8, 10), SegmentStatus.CONFIRMED) in statuses
    assert (at(8, 10), at(8, 15), SegmentStatus.CONFIRMED) in statuses
    assert (at(8, 15), at(9, 0), SegmentStatus.STOPPED) in statuses


def test_duplicate_same_value_second_source_does_not_change_result() -> None:
    base = reconcile(canonical_bundle()).shifts[0]
    duplicated = reconcile(duplicate_source_bundle()).shifts[0]

    assert duplicated.confirmed_average == base.confirmed_average == Fraction(40, 3)
    assert duplicated.confirmed_seconds == base.confirmed_seconds == 900
    assert duplicated.confirmed_integral == base.confirmed_integral
    assert duplicated.stop_intervals == base.stop_intervals

    first_segment = next(
        segment
        for segment in duplicated.segments
        if segment.start == at(8, 0) and segment.end == at(8, 10)
    )
    assert first_segment.status is SegmentStatus.CONFIRMED
    assert first_segment.value == 10
    assert set(first_segment.source_ids) == {"src-a", "src-b"}
    reading_evidence = [item for item in first_segment.evidence if item.kind == "reading"]
    assert {item.ref_id for item in reading_evidence} == {"r-10min-10", "r-b-10"}
    assert all(item.value == 10 for item in reading_evidence)

    # 班次透视保留“实际观测源”
    assert duplicated.observed_sources == ["src-a", "src-b"]
    assert base.observed_sources == ["src-a"]


def test_two_conflicting_minutes_are_parallel_pending_with_both_sources() -> None:
    result = reconcile(conflict_bundle())
    report = result.shifts[0]
    pending = result.pending_conflicts()

    assert len(pending) == 1
    interval = pending[0]
    assert (interval.start, interval.end) == (at(8, 3), at(8, 5))
    assert interval.seconds == 120
    assert interval.minutes == 2

    # 两路证据并列可查，相冲值都在
    reading_evidence = [item for item in interval.evidence if item.kind == "reading"]
    assert len(reading_evidence) == 2
    by_source = {item.source_id: item for item in reading_evidence}
    assert set(by_source) == {"src-a", "src-b"}
    assert by_source["src-a"].value == 10
    assert by_source["src-b"].value == 12
    assert interval.values == (Fraction(10), Fraction(12))
    assert interval.label_zh == "并列待核(两源证据)"

    # 冲突两分钟被排除在已确认统计之外：(3+5)*10 + 5*20 = 180 值·分钟 / 13 分钟
    assert report.confirmed_seconds == 13 * 60
    assert report.confirmed_average == Fraction(180, 13)
    assert report.conflict_seconds == 2 * 60

    conflict_segment = next(
        segment
        for segment in report.segments
        if segment.start == at(8, 3) and segment.end == at(8, 5)
    )
    assert conflict_segment.status is SegmentStatus.PENDING_CONFLICT
    assert conflict_segment.value is None
    assert set(conflict_segment.source_ids) == {"src-a", "src-b"}


def test_explicit_stop_is_never_treated_as_zero() -> None:
    report = reconcile(canonical_bundle()).shifts[0]
    stop_segment = next(
        segment for segment in report.segments if segment.status is SegmentStatus.STOPPED
    )
    assert stop_segment.value is None
    assert stop_segment.source_ids == ("src-a",)

    # 错误口径：把停采 45 分钟补零摊入 60 分钟班次 → 200/60 = 3又1/3
    wrong_zero_average = Fraction(200, 60)
    assert wrong_zero_average == Fraction(10, 3)
    # 正确口径停采不进分母，仍是 13又1/3
    assert report.confirmed_average == Fraction(40, 3)
    assert report.confirmed_average != wrong_zero_average


def test_dense_sampling_station_inflates_naive_row_average() -> None:
    rows = frequency_bias_rows()
    assert len(rows) == 32  # 密采 30 行 + 疏采 2 行

    naive = naive_row_average(rows)
    assert naive == Fraction(155, 4)  # 1240 / 32 = 38.75

    report = reconcile(frequency_bias_bundle()).shifts[0]
    assert report.confirmed_average == Fraction(30)

    dense = report.device_reports["GZ-DENSE"]
    sparse = report.device_reports["GZ-SPARSE"]
    assert dense.confirmed_average == Fraction(40)   # (10*20 + 100*10)/30
    assert sparse.confirmed_average == Fraction(20)

    # 旧的行平均让密采高值站凭 30/32 的行数主导，明显放大峰值
    assert naive > report.confirmed_average
    assert float(naive) == pytest.approx(38.75)
    assert float(report.confirmed_average) == pytest.approx(30.0)


def test_cross_shift_interval_split_and_attributed_to_real_shift() -> None:
    result = reconcile(cross_shift_bundle())
    night = result.shift_reports["night-20261209"]
    day = result.shift_reports["day-20261210"]

    night_cross = [
        segment
        for segment in night.segments
        if segment.start == datetime(2026, 12, 10, 7, 50)
        and segment.end == at(8)
    ]
    day_cross = [
        segment for segment in day.segments if segment.start == at(8) and segment.end == at(8, 10)
    ]
    assert len(night_cross) == 1
    assert len(day_cross) == 1
    assert night_cross[0].seconds == 600 and night_cross[0].value == 10
    assert day_cross[0].seconds == 600 and day_cross[0].value == 10
    # 两段都能回溯到同一条跨班签认读数
    assert night_cross[0].parent_reading_ids == ("r-cross-boundary-10",)
    assert day_cross[0].parent_reading_ids == ("r-cross-boundary-10",)

    # 夜班只合计班界上段：10 * 600 秒
    assert night.confirmed_integral == Fraction(6000)
    assert night.confirmed_seconds == 600
    # 白班：08:00-08:10 值10 + 08:10-08:20 值20
    assert day.confirmed_seconds == 1200
    assert day.confirmed_integral == Fraction(10 * 600 + 20 * 600)
    assert day.confirmed_average == Fraction(15)

    # 每个设备-班次的原子片完整铺满班次跨度
    for report in (night, day):
        for device_report in report.device_reports.values():
            assert sum(segment.seconds for segment in device_report.segments) == report.shift.seconds


def test_device_without_evidence_is_full_uncovered_not_zero() -> None:
    bundle = InputBundle(
        shifts=[Shift("s1", at(8), at(9))],
        devices=["GZ-EMPTY"],
    )
    report = reconcile(bundle).shifts[0]
    device = report.device_reports["GZ-EMPTY"]
    assert len(device.segments) == 1
    assert device.segments[0].status is SegmentStatus.UNCOVERED
    assert device.segments[0].value is None
    assert device.uncovered_seconds == 3600
    assert device.confirmed_average is None
    assert report.confirmed_average is None


# ---------------------------------------------------------------------------
# 版本化持久化：真实保存、独立重开、旧版可对回依据
# ---------------------------------------------------------------------------


def test_versioned_pivot_and_detail_are_saved_and_reopenable(tmp_path: Path) -> None:
    store = ReportStore(tmp_path / "store")
    bundle = conflict_bundle()
    result = reconcile(bundle)
    saved = store.save(bundle, result)

    version_dir = tmp_path / "store" / "versions" / saved.version_id
    for filename in (
        "manifest.json",
        "inputs.json",
        "pivot.json",
        "pivot_shift.csv",
        "pivot_device.csv",
        "detail.jsonl",
        "detail.csv",
        "stats.json",
    ):
        assert (version_dir / filename).exists(), filename

    # 用全新的 Store 实例（模拟新进程）独立重开
    reopened = ReportStore(tmp_path / "store").open(saved.version_id)
    assert reopened.version_id == "v0001"
    assert reopened.bundle.bundle_id == "scenario-c-conflict"
    assert len(reopened.details) == len(result.all_segments())

    verification = reopened.verify()
    assert verification.ok, verification.differences
    assert verification.recompute_match
    assert verification.pivot_detail_match
    assert all(check["ok"] for check in verification.file_checks)

    headline = reopened.headline()[0]
    assert headline["confirmed_average_exact"] == "180/13"
    assert headline["conflict_minutes"] == "2"
    assert headline["observed_sources"] == ["src-a", "src-b"]

    # detail.jsonl 每行可独立解析，冲突两分钟带两路证据
    lines = (version_dir / "detail.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == len(reopened.details)
    conflict_rows = [json.loads(line) for line in lines if json.loads(line)["status"] == "pending_conflict"]
    assert len(conflict_rows) == 1
    assert conflict_rows[0]["start"] == at(8, 3).isoformat()
    assert len(conflict_rows[0]["evidence"]) == 2

    # CSV 透视与明细可被标准 csv 模块读取
    with (version_dir / "pivot_shift.csv").open(encoding="utf-8") as handle:
        pivot_rows = list(csv.DictReader(handle))
    assert len(pivot_rows) == 1
    assert pivot_rows[0]["shift_id"] == "day-20261210"
    assert pivot_rows[0]["confirmed_average_exact"] == "180/13"
    with (version_dir / "detail.csv").open(encoding="utf-8") as handle:
        detail_rows = list(csv.DictReader(handle))
    assert {row["status"] for row in detail_rows} >= {"confirmed", "pending_conflict", "stopped"}


def test_new_confirmation_changes_only_target_window_and_old_version_stays(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "store"
    store = ReportStore(store_root)

    v1_bundle = conflict_bundle()
    v1_result = reconcile(v1_bundle)
    v1_saved = store.save(v1_bundle, v1_result)
    assert v1_saved.version_id == "v0001"

    v1_dir = store_root / "versions" / "v0001"
    v1_file_hashes_before = {
        path.name: sha256_file(path)
        for path in v1_dir.iterdir() if path.is_file()
    }

    # 新收到的确认只裁决冲突的两分钟窗
    v2_bundle = resolved_bundle()
    v2_result = reconcile(v2_bundle)
    v2_saved = store.save(v2_bundle, v2_result, parent_version_id=v1_saved.version_id)
    assert v2_saved.version_id == "v0002"
    assert v2_saved.manifest["parent_version_id"] == "v0001"

    # 旧版目录字节级未变
    for name, expected in v1_file_hashes_before.items():
        assert (v1_dir / name).exists()
        assert sha256_file(v1_dir / name) == expected

    # 两个版本都能从磁盘独立重开并自证
    v1 = ReportStore(store_root).open("v0001")
    v2 = ReportStore(store_root).open("v0002")
    assert v1.verify().ok
    assert v2.verify().ok

    assert len(v1.pending_conflicts()) == 1
    assert v1.pivot_rows[0]["confirmed_average_exact"] == "180/13"
    assert v1.pivot_rows[0]["conflict_minutes"] == "2"

    assert v2.pending_conflicts() == []
    assert v2.pivot_rows[0]["confirmed_average_exact"] == "40/3"
    assert v2.pivot_rows[0]["conflict_minutes"] == "0"
    assert v2.headline()[0]["provable_hours_exact"] == "1/4"

    # 逐窗对比：只有 08:03~08:05 两片的归类/取值变化，其余完全一致
    v1_segments = {(s.start, s.end): s for s in v1.details}
    v2_segments = {(s.start, s.end): s for s in v2.details}
    assert set(v1_segments) == set(v2_segments)
    for key in v1_segments:
        old = v1_segments[key]
        new = v2_segments[key]
        if key == (at(8, 3), at(8, 5)):
            assert old.status is SegmentStatus.PENDING_CONFLICT
            assert new.status is SegmentStatus.CONFIRMED
            assert new.value == Fraction(10)
            assert new.resolved_by == "conf-resolve-0803"
            # 原始两路相冲证据仍保留在新版明细中，可追溯
            assert {item.ref_id for item in new.evidence} >= {
                "r-10min-10",
                "r-b-conflict-2min",
                "conf-resolve-0803",
            }
        else:
            assert old.status == new.status
            assert old.value == new.value

    versions = ReportStore(store_root).list_versions()
    assert [entry["version_id"] for entry in versions] == ["v0001", "v0002"]

    latest = ReportStore(store_root).open_latest()
    assert latest.version_id == "v0002"


def test_confirmation_endorsing_a_source_resolves_window(tmp_path: Path) -> None:
    bundle = conflict_bundle()
    bundle.confirmations.append(
        Confirmation(
            "conf-endorse-b", "GZ-01", at(8, 3), at(8, 5),
            source_id="src-b", confirmed_at=at(8, 21),
        )
    )
    result = reconcile(bundle)
    segment = next(
        segment for segment in result.all_segments()
        if segment.start == at(8, 3) and segment.end == at(8, 5)
    )
    assert segment.status is SegmentStatus.CONFIRMED
    assert segment.value == 12
    assert segment.resolved_by == "conf-endorse-b"


def test_unknown_version_and_empty_store_errors(tmp_path: Path) -> None:
    store = ReportStore(tmp_path / "empty")
    with pytest.raises(KeyError):
        store.open("v9999")
    with pytest.raises(FileNotFoundError):
        store.open_latest()


def test_input_bundle_json_roundtrip_preserves_exact_fractions(tmp_path: Path) -> None:
    bundle = conflict_bundle()
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(bundle.to_dict(), ensure_ascii=False), encoding="utf-8")
    restored = InputBundle.from_dict(json.loads(path.read_text(encoding="utf-8")))
    result_original = reconcile(bundle)
    result_restored = reconcile(restored)
    assert result_restored.pivot_rows()[0]["confirmed_average_exact"] == "180/13"
    assert result_restored.all_segments() == result_original.all_segments()


# ---------------------------------------------------------------------------
# CLI 与端到端 demo
# ---------------------------------------------------------------------------


def test_cli_build_list_show_verify(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "cli-store"
    input_path = tmp_path / "input.json"
    input_path.write_text(
        json.dumps(conflict_bundle().to_dict(), ensure_ascii=False), encoding="utf-8"
    )

    assert cli_main(["build", "--input", str(input_path), "--store", str(store)]) == 0
    build_out = capsys.readouterr().out
    assert "已保存版本 v0001" in build_out
    assert "13又11/13" in build_out  # 180/13 的中文带分数

    assert cli_main(["list", "--store", str(store)]) == 0
    list_out = capsys.readouterr().out
    assert "v0001" in list_out and "scenario-c-conflict" in list_out

    assert cli_main(["show", "--store", str(store), "--version", "v0001", "--detail"]) == 0
    show_out = capsys.readouterr().out
    assert "并列待核" in show_out
    assert "src-b" in show_out and "r-b-conflict-2min" in show_out

    assert cli_main(["verify", "--store", str(store), "--version", "v0001"]) == 0
    verify_out = capsys.readouterr().out
    assert '"ok": true' in verify_out


def test_demo_self_check_passes_and_writes_versions(tmp_path: Path) -> None:
    result = run_demo(tmp_path / "demo-store")
    assert result["verify_v1"]["ok"] is True
    assert result["verify_v2"]["ok"] is True
    assert result["version_ids"] == ["v0001", "v0002"]
    store_dir = Path(result["store_root"])
    assert (store_dir / "versions" / "v0001" / "pivot.json").exists()
    assert (store_dir / "versions" / "v0002" / "detail.jsonl").exists()


def test_python_m_module_cli_reopens_version(tmp_path: Path) -> None:
    store_root = tmp_path / "module-store"
    saved = ReportStore(store_root).save(conflict_bundle(), reconcile(conflict_bundle()))
    proc = subprocess.run(
        [sys.executable, "-m", "gauge_shift", "verify",
         "--store", str(store_root), "--version", saved.version_id],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert '"ok": true' in proc.stdout


# ---------------------------------------------------------------------------
# 模型约束与时间工具
# ---------------------------------------------------------------------------


def test_invalid_intervals_rejected() -> None:
    with pytest.raises(ValueError):
        Reading("r", "d", "s", 1, at(9), at(8))
    with pytest.raises(ValueError):
        StopInterval("st", "d", "s", at(9), at(8))
    with pytest.raises(ValueError):
        Shift("sh", at(9), at(8))


def test_sources_and_devices_union_includes_declared() -> None:
    bundle = InputBundle(
        shifts=[Shift("s", at(8), at(9))],
        sources=[Source("src-declared", "声明源")],
        readings=[Reading("r1", "d1", "src-a", 1, at(8), at(8, 1))],
        devices=["d2"],
    )
    assert bundle.device_ids() == ["d1", "d2"]
    assert set(bundle.source_ids()) == {"src-declared", "src-a"}
