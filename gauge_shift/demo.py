"""题目叙事场景的可执行规格与演示。

运行 ``python -m gauge_shift demo`` 会：

1. 复现 8:00 起值 10 有效十分钟、随后值 20 有效五分钟、之后停采，
   确认的十五分钟时间加权平均恰为 ``13又1/3``；
2. 验证第二路同值只给前十分钟增加样本时结果不变；
3. 验证另路在其中两分钟给出相冲值时，这两分钟成为两路证据并列的
   待核区间；
4. 把冲突版保存为 v1，再收到裁决确认后保存 v2，重开两版并自证
   旧版依据不变；
5. 复现跨班区间在 8:00 边界拆成上下两段、按真实归属合计；
6. 对照旧的抓取行算术平均如何被密采站放大、把停采当零。
"""

from __future__ import annotations

from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from .legacy import RawRow, naive_row_average
from .model import (
    Confirmation,
    InputBundle,
    Reading,
    Source,
    Shift,
    StopInterval,
)
from .reconcile import reconcile
from .store import ReportStore
from .timeutil import fmt_range_zh, mixed_number_zh

DAY = datetime(2026, 12, 10)


def at(hour: int, minute: int = 0, day: datetime = DAY) -> datetime:
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def canonical_bundle() -> InputBundle:
    """场景 A：10 有效 10 分钟 + 20 有效 5 分钟 + 随后停采。"""
    shift = Shift("day-20261210", at(8), at(9), name="白班 08:00-09:00")
    sources = [
        Source("src-a", "一号库区采集链路", zone="一号库区"),
    ]
    readings = [
        Reading(
            "r-10min-10", "GZ-01", "src-a", 10, at(8, 0), at(8, 10),
            signed_at=at(7, 59), evidence_code="SIGN-1001",
            note="8点起签认值10，有效十分钟",
        ),
        Reading(
            "r-5min-20", "GZ-01", "src-a", 20, at(8, 10), at(8, 15),
            signed_at=at(8, 9), evidence_code="SIGN-1002",
            note="随后签认值20，有效五分钟",
        ),
    ]
    stops = [
        StopInterval(
            "stop-0815-0900", "GZ-01", "src-a", at(8, 15), at(9),
            reason="采集网关离线，明确停采", signed_at=at(8, 16),
        ),
    ]
    return InputBundle(
        shifts=[shift],
        sources=sources,
        readings=readings,
        stops=stops,
        bundle_id="scenario-a-canonical",
    )


def duplicate_source_bundle() -> InputBundle:
    """场景 B：第二路同值，只让前十分钟多了样本。"""
    bundle = canonical_bundle()
    bundle.sources.append(Source("src-b", "二号库区冗余链路", zone="一号库区"))
    bundle.readings.append(
        Reading(
            "r-b-10", "GZ-01", "src-b", 10, at(8, 0), at(8, 10),
            signed_at=at(7, 59), evidence_code="SIGN-B-2001",
            note="第二路同值，仅覆盖前十分钟",
        )
    )
    bundle.bundle_id = "scenario-b-duplicate-source"
    return bundle


def conflict_bundle() -> InputBundle:
    """场景 C：第二路在 08:03-08:05 两分钟给出相冲值 12。"""
    bundle = canonical_bundle()
    bundle.sources.append(Source("src-b", "二号库区冗余链路", zone="一号库区"))
    bundle.readings.append(
        Reading(
            "r-b-conflict-2min", "GZ-01", "src-b", 12, at(8, 3), at(8, 5),
            signed_at=at(8, 4), evidence_code="SIGN-B-2002",
            note="另一路对同一两分钟给出相冲值12",
        )
    )
    bundle.bundle_id = "scenario-c-conflict"
    return bundle


def resolved_bundle() -> InputBundle:
    """场景 C 收到新签认：裁决冲突两分钟采用 A 路值 10。"""
    bundle = conflict_bundle()
    bundle.confirmations.append(
        Confirmation(
            "conf-resolve-0803", "GZ-01", at(8, 3), at(8, 5),
            value=10, source_id="src-a", confirmed_at=at(8, 20),
            note="班次复核签认：两分钟以A路10为准",
        )
    )
    bundle.bundle_id = "scenario-c-resolved-v2"
    return bundle


def cross_shift_bundle() -> InputBundle:
    """场景 D：07:50-08:10 的值 10 跨 08:00 班界，另有 08:10-08:20 值20。"""
    night = Shift(
        "night-20261209",
        datetime(2026, 12, 9, 20, 0),
        at(8, 0),
        name="夜班 20:00-次日08:00",
    )
    day = Shift("day-20261210", at(8), at(16), name="白班 08:00-16:00")
    sources = [Source("src-a", "一号库区采集链路", zone="一号库区")]
    readings = [
        Reading(
            "r-cross-boundary-10", "GZ-02", "src-a", 10, at(7, 50), at(8, 10),
            signed_at=at(7, 49), evidence_code="SIGN-3001",
            note="一个签认值跨班界，上下两段各十分钟",
        ),
        Reading(
            "r-day-20", "GZ-02", "src-a", 20, at(8, 10), at(8, 20),
            signed_at=at(8, 9), evidence_code="SIGN-3002",
        ),
    ]
    return InputBundle(
        shifts=[night, day],
        sources=sources,
        readings=readings,
        bundle_id="scenario-d-cross-shift",
    )


def frequency_bias_bundle() -> InputBundle:
    """双库区频率偏差数据的签认有效时段（新口径输入）。

    密采站 GZ-DENSE：08:00-08:20 值 10，08:20-08:30 峰值 100；
    疏采站 GZ-SPARSE：08:00-08:30 恒值 20。
    """
    shift = Shift("bias-0800-0830", at(8), at(8, 30), name="频率偏差对照班")
    sources = [
        Source("src-dense", "高频采集库区", zone="高频库区"),
        Source("src-sparse", "低频采集库区", zone="低频库区"),
    ]
    readings = [
        Reading("dense-base", "GZ-DENSE", "src-dense", 10, at(8, 0), at(8, 20)),
        Reading("dense-peak", "GZ-DENSE", "src-dense", 100, at(8, 20), at(8, 30)),
        Reading("sparse-flat", "GZ-SPARSE", "src-sparse", 20, at(8, 0), at(8, 30)),
    ]
    return InputBundle(
        shifts=[shift], sources=sources, readings=readings,
        bundle_id="scenario-e-frequency-bias",
    )


def frequency_bias_rows() -> list[RawRow]:
    """同一数据的原始抓取行：密采站每分钟一行，疏采站每 15 分钟一行。"""
    rows: list[RawRow] = []
    for minute in range(20):
        rows.append(RawRow("GZ-DENSE", "src-dense", at(8, minute), 10))
    for minute in range(20, 30):
        rows.append(RawRow("GZ-DENSE", "src-dense", at(8, minute), 100))
    for minute in (0, 15):
        rows.append(RawRow("GZ-SPARSE", "src-sparse", at(8, minute), 20))
    return rows


class DemoFailure(RuntimeError):
    pass


def check(condition: bool, message: str, failures: list[str]) -> None:
    if not condition:
        failures.append(message)


def render_shift(report: Any, indent: str = "  ") -> list[str]:
    lines = [
        f"{indent}班次 {report.shift.shift_id}（{report.shift.name or '未命名'}）"
        f" {fmt_range_zh(report.shift.start, report.shift.end)}",
        f"{indent}  实际观测源: {', '.join(report.observed_sources) or '（无）'}",
        f"{indent}  确认覆盖: {report.confirmed_seconds / 60:g} 分钟 "
        f"= 可证工时 {report.provable_hours:g} 小时",
    ]
    average = report.confirmed_average
    if average is not None:
        lines.append(
            f"{indent}  确认积压时间加权平均: {mixed_number_zh(average)} "
            f"（精确 {average.numerator}/{average.denominator}，浮点 {float(average):.6f}）"
        )
    else:
        lines.append(f"{indent}  确认积压平均: 无确认覆盖（不得记为 0）")
    for interval in report.pending_conflicts:
        values = " / ".join(mixed_number_zh(value) for value in interval.values)
        sources = ", ".join(
            f"{item.source_id}={mixed_number_zh(item.value) if item.value is not None else '停采'}"
            f"[{item.ref_id}]"
            for item in interval.evidence
            if item.kind in ("reading", "stop")
        )
        lines.append(
            f"{indent}  待核区间 {fmt_range_zh(interval.start, interval.end)} "
            f"（{interval.minutes} 分钟，冲突值 {values}）→ 两源并列证据: {sources}"
        )
    for interval in report.stop_intervals:
        lines.append(
            f"{indent}  明确停采 {fmt_range_zh(interval.start, interval.end)} "
            f"（{interval.minutes} 分钟，来源 "
            f"{', '.join(sorted({e.source_id for e in interval.evidence if e.source_id}))}）"
        )
    for interval in report.uncovered_intervals:
        lines.append(
            f"{indent}  无覆盖 {fmt_range_zh(interval.start, interval.end)}"
            f"（{interval.minutes} 分钟）"
        )
    return lines


def run_demo(store_root: str | Path = "gauge_report_demo_store") -> dict[str, Any]:
    failures: list[str] = []
    output: list[str] = []

    def emit(line: str = "") -> None:
        output.append(line)
        print(line)

    emit("=" * 72)
    emit("班次 Gauge 对账与版本化报告 · 叙事场景自检")
    emit("=" * 72)

    # 场景 A
    result_a = reconcile(canonical_bundle())
    report_a = result_a.shifts[0]
    avg_a = report_a.confirmed_average
    emit("\n[场景 A] 8:00 值10 有效10分钟 → 值20 有效5分钟 → 之后停采")
    for line in render_shift(report_a):
        emit(line)
    check(avg_a == Fraction(40, 3), f"A 平均应为 40/3=13又1/3，实际 {avg_a}", failures)
    check(report_a.confirmed_seconds == 900, "A 确认覆盖应为 15 分钟(900秒)", failures)
    check(report_a.provable_hours == 0.25, "A 可证工时应为 0.25 小时", failures)
    check(sum(i.seconds for i in report_a.stop_intervals) == 2700,
          "A 停采应为 45 分钟(2700秒)", failures)

    # 场景 B
    result_b = reconcile(duplicate_source_bundle())
    report_b = result_b.shifts[0]
    emit("\n[场景 B] 第二路同值只让前十分钟多了样本")
    for line in render_shift(report_b):
        emit(line)
    check(report_b.confirmed_average == avg_a, "B 结果必须与 A 完全一致", failures)
    check(report_b.confirmed_seconds == report_a.confirmed_seconds,
          "B 确认时长不得因重复样本增加", failures)
    first_segment = [s for s in report_b.segments if s.start == at(8) and s.end == at(8, 10)][0]
    check(set(first_segment.source_ids) == {"src-a", "src-b"},
          "B 前十分钟片段应保留两个实际观测源", failures)

    # 场景 C + 版本演进
    emit("\n[场景 C] 其中两分钟另一路给出相冲值 12 → 并列待核")
    bundle_c = conflict_bundle()
    result_c = reconcile(bundle_c)
    report_c = result_c.shifts[0]
    for line in render_shift(report_c):
        emit(line)
    conflicts = result_c.pending_conflicts()
    check(len(conflicts) == 1, f"C 应有 1 个待核区间，实际 {len(conflicts)}", failures)
    if conflicts:
        pending = conflicts[0]
        check((pending.start, pending.end) == (at(8, 3), at(8, 5)),
              "待核区间必须恰为 08:03~08:05 两分钟", failures)
        check(pending.seconds == 120, "待核时长应为 2 分钟", failures)
        check(len(pending.evidence) >= 2 and len(pending.values) == 2,
              "待核区间必须并列两路证据与两个相冲值", failures)
        source_values = {
            item.source_id: item.value
            for item in pending.evidence
            if item.kind == "reading"
        }
        check(source_values == {"src-a": Fraction(10), "src-b": Fraction(12)},
              f"两源证据值应为 A=10/B=12，实际 {source_values}", failures)
    check(report_c.confirmed_average == Fraction(180, 13),
          f"C 排除冲突两分钟后确认平均应为 180/13，实际 {report_c.confirmed_average}",
          failures)

    store = ReportStore(store_root)
    saved_v1 = store.save(bundle_c, result_c)
    emit(f"\n[版本] 冲突版已真实保存: {saved_v1.version_id} -> {saved_v1.path}")

    bundle_v2 = resolved_bundle()
    result_v2 = reconcile(bundle_v2)
    saved_v2 = store.save(bundle_v2, result_v2, parent_version_id=saved_v1.version_id)
    emit(f"[版本] 收到新签认后保存新版: {saved_v2.version_id} "
         f"(父版本 {saved_v2.manifest['parent_version_id']}) -> {saved_v2.path}")

    reopened_v1 = store.open(saved_v1.version_id)
    reopened_v2 = store.open(saved_v2.version_id)
    verify_v1 = reopened_v1.verify()
    verify_v2 = reopened_v2.verify()
    emit(f"[重开] {saved_v1.version_id} 校验 ok={verify_v1.ok}；"
         f"{saved_v2.version_id} 校验 ok={verify_v2.ok}")
    if not verify_v1.ok:
        failures.extend(f"v1 校验失败: {diff}" for diff in verify_v1.differences)
    if not verify_v2.ok:
        failures.extend(f"v2 校验失败: {diff}" for diff in verify_v2.differences)

    v1_conflicts = reopened_v1.pending_conflicts()
    v2_conflicts = reopened_v2.pending_conflicts()
    check(len(v1_conflicts) == 1 and v1_conflicts[0].seconds == 120,
          "旧版 v1 重开后仍须查得两分钟并列待核", failures)
    check(len(v2_conflicts) == 0, "新版 v2 裁决后不应再有冲突待核", failures)
    v2_avg = reopened_v2.pivot_rows[0]["confirmed_average_exact"]
    check(v2_avg == "40/3", f"v2 覆盖窗修正后确认平均应回到 40/3，实际 {v2_avg}", failures)
    resolved_segments = [
        seg for seg in reopened_v2.details
        if seg.start == at(8, 3) and seg.end == at(8, 5)
    ]
    check(len(resolved_segments) == 1
          and resolved_segments[0].status.value == "confirmed"
          and resolved_segments[0].value == Fraction(10)
          and resolved_segments[0].resolved_by == "conf-resolve-0803",
          "v2 中仅对应两分钟窗改为已确认(值10, 带裁决依据)", failures)
    emit("[重开] v1 统计: "
         f"平均 {reopened_v1.pivot_rows[0]['confirmed_average_exact']} / "
         f"待核 {reopened_v1.pivot_rows[0]['conflict_minutes']} 分钟；"
         f"v2 统计: 平均 {v2_avg} / 待核 "
         f"{reopened_v2.pivot_rows[0]['conflict_minutes']} 分钟")
    emit(f"[文件] 每版均含 pivot.json/pivot_shift.csv/pivot_device.csv/"
         f"detail.jsonl/detail.csv/inputs.json/manifest.json，可独立重开")

    # 场景 D 跨班
    emit("\n[场景 D] 跨班区间 07:50~08:10 值10，按班界真实归属合计")
    result_d = reconcile(cross_shift_bundle())
    for report in result_d.shifts:
        for line in render_shift(report):
            emit(line)
    night = result_d.shift_reports["night-20261209"]
    day = result_d.shift_reports["day-20261210"]
    night_cross = [s for s in night.segments if s.start == at(7, 50) and s.end == at(8)]
    day_cross = [s for s in day.segments if s.start == at(8) and s.end == at(8, 10)]
    check(len(night_cross) == 1 and night_cross[0].seconds == 600
          and night_cross[0].value == Fraction(10),
          "夜班应归属班界上段 07:50~08:00 十分钟值10", failures)
    check(len(day_cross) == 1 and day_cross[0].seconds == 600
          and day_cross[0].value == Fraction(10),
          "白班应归属班界下段 08:00~08:10 十分钟值10", failures)
    check(night.confirmed_integral == Fraction(100 * 60),
          f"夜班合计应为 10*600=6000 值·秒，实际 {night.confirmed_integral}", failures)
    check(day.confirmed_average == Fraction(15),
          f"白班两段平均应为 (10*10+20*10)/20=15，实际 {day.confirmed_average}", failures)

    # 旧口径对照
    emit("\n[对照1] 不同库区采样频率差很多：直接平均抓取行，密采站峰值被放大")
    bias_rows = frequency_bias_rows()
    naive_bias = naive_row_average(bias_rows)
    bias_result = reconcile(frequency_bias_bundle())
    bias_report = bias_result.shifts[0]
    emit(f"  原始行共 {len(bias_rows)} 行：密采站 30 行（含峰值100平台10行），"
         f"疏采站仅 2 行")
    emit(f"  旧口径全部抓取行算术平均 = {mixed_number_zh(naive_bias)}"
         f"（{float(naive_bias):.4f}，密采高值站凭行数主导）")
    emit(f"  新口径按有效时长加权的班平均 = {mixed_number_zh(bias_report.confirmed_average)}"
         f"（{float(bias_report.confirmed_average):.4f}；"
         f"密采站自身时长平均 {mixed_number_zh(bias_report.device_reports['GZ-DENSE'].confirmed_average)}、"
         f"疏采站 {mixed_number_zh(bias_report.device_reports['GZ-SPARSE'].confirmed_average)}）")
    check(naive_bias == Fraction(155, 4), f"密采偏差旧口径应为 155/4=38.75，实际 {naive_bias}", failures)
    check(bias_report.confirmed_average == Fraction(30),
          f"时长加权跨站平均应为 30，实际 {bias_report.confirmed_average}", failures)
    check(naive_bias > bias_report.confirmed_average,
          "密采放大下旧口径应显著高于时长加权口径", failures)

    emit("\n[对照2] 停采期间被当成零")
    correct = report_a.confirmed_average
    wrong_zero = Fraction(200, 60)
    emit(f"  场景A 若把 08:15~09:00 停采的 45 分钟当零摊入整小时："
         f"错误平均 = {mixed_number_zh(wrong_zero)}（=200/60）；"
         f"正确口径停采不进分母，仍为 {mixed_number_zh(correct)}")
    check(wrong_zero == Fraction(10, 3) and correct == Fraction(40, 3),
          "停采补零会把 13又1/3 错算成 3又1/3", failures)

    emit("\n" + "=" * 72)
    if failures:
        emit(f"自检未通过 {len(failures)} 项:")
        for message in failures:
            emit(f"  ✗ {message}")
        raise DemoFailure("; ".join(failures))
    emit("全部场景自检通过：13又1/3、重复源不变、两分钟并列待核、"
         "版本独立重开、跨班归属、旧口径偏差均符合规格。")
    emit(f"演示版本库: {Path(store_root).resolve()}")
    emit("=" * 72)
    return {
        "output": output,
        "store_root": str(Path(store_root).resolve()),
        "version_ids": [entry["version_id"] for entry in store.list_versions()],
        "verify_v1": verify_v1.to_dict(),
        "verify_v2": verify_v2.to_dict(),
    }
