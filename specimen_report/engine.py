"""配对与签收的纯逻辑核心。

规则要点：
- 配对键固定为 (试片, 测次)：两套切分规则下试片显示名可以重复，但绝不
  跨测次凑对。
- 同一 (窗, 侧, 键, 版次) 出现两张取值不同的读数即同版冲突，整版挂起待核。
- 获准补测以更高版次只覆盖本侧；未获准的读数一律不参与有效集合。
- 正式结果严格受签收记录门控：键必须在该侧该窗的签收范围内，且读数版次
  与签收版次一致（同版）。
- 只有签收记录实际引用的冲突（active）才会阻塞该窗发布；已被更高版次
  补测取代的旧冲突不再影响状态。
"""

from collections import defaultdict
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .model import (
    Conflict,
    Pair,
    PairKey,
    Reading,
    Receipt,
    Side,
    WindowReport,
    WindowStatus,
)
from .stats import overall_statistics, two_d_covariance, two_d_mean

Locator = Tuple[str, Side, PairKey, int]
Slot = Tuple[str, Side, PairKey]


def _reading_index(
    readings: Iterable[Reading],
) -> Dict[Locator, List[Reading]]:
    index: Dict[Locator, List[Reading]] = defaultdict(list)
    for reading in readings:
        index[
            (
                reading.window,
                reading.side,
                (reading.specimen, reading.run),
                reading.edition,
            )
        ].append(reading)
    return index


def find_conflicts(readings: Iterable[Reading]) -> List[Conflict]:
    """返回全部同版冲突：同窗、同侧、同键、同版次但取值不一致。"""
    conflicts: List[Conflict] = []
    for (window, side, (specimen, run), edition), group in sorted(
        _reading_index(readings).items(),
        key=lambda item: (item[0][0], item[0][1].value, item[0][2], item[0][3]),
    ):
        values = tuple(sorted({reading.value for reading in group}))
        if len(values) > 1:
            conflicts.append(
                Conflict(
                    specimen=specimen,
                    run=run,
                    side=side,
                    window=window,
                    edition=edition,
                    values=values,
                )
            )
    return conflicts


def _conflict_locators(conflicts: Sequence[Conflict]) -> Set[Locator]:
    return {
        (
            conflict.window,
            conflict.side,
            (conflict.specimen, conflict.run),
            conflict.edition,
        )
        for conflict in conflicts
    }


def select_editions(
    readings: Iterable[Reading], conflicts: Sequence[Conflict]
) -> Dict[Slot, int]:
    """每个 (窗, 侧, 键) 选定一个有效版次。

    只考虑获准读数；排除冲突版次后取最高版次。未获准补测不影响选择。
    """
    blocked = _conflict_locators(conflicts)
    editions: Dict[Slot, int] = {}
    for reading in readings:
        if not reading.approved:
            continue
        locator = (
            reading.window,
            reading.side,
            (reading.specimen, reading.run),
            reading.edition,
        )
        if locator in blocked:
            continue
        slot = (reading.window, reading.side, (reading.specimen, reading.run))
        editions[slot] = max(editions.get(slot, reading.edition), reading.edition)
    return editions


def make_receipt(
    window: str,
    side: Side,
    keys: Iterable[PairKey],
    readings: Sequence[Reading],
) -> Receipt:
    """为一侧一窗构造签收记录，钉住每个范围项实际签收的版次。

    签收只排除未获准读数；冲突版次同样会被钉住，是否有效交由引擎判定，
    以便同版冲突在正式结果中显式挂起。
    """
    pinned_editions: Dict[PairKey, int] = {}
    for reading in readings:
        if (
            reading.window != window
            or reading.side != side
            or not reading.approved
        ):
            continue
        key = (reading.specimen, reading.run)
        pinned_editions[key] = max(
            pinned_editions.get(key, reading.edition), reading.edition
        )
    pinned = {key: pinned_editions[key] for key in keys if key in pinned_editions}
    return Receipt(window=window, side=side, items=frozenset(keys), editions=pinned)


def _receipt_index(receipts: Iterable[Receipt]) -> Dict[Tuple[str, Side], Receipt]:
    return {(receipt.window, receipt.side): receipt for receipt in receipts}


def build_window_report(
    window: str,
    readings: Sequence[Reading],
    receipts: Mapping[Tuple[str, Side], Receipt],
    conflicts: Sequence[Conflict],
) -> WindowReport:
    """依据两侧实际签收范围生成单窗正式结果。"""
    blocked = _conflict_locators(conflicts)
    selected = select_editions(readings, conflicts)
    conflict_by_locator = {
        (
            conflict.window,
            conflict.side,
            (conflict.specimen, conflict.run),
            conflict.edition,
        ): conflict
        for conflict in conflicts
    }
    readings_by_locator: Dict[Locator, Reading] = {
        (
            reading.window,
            reading.side,
            (reading.specimen, reading.run),
            reading.edition,
        ): reading
        for reading in readings
        if reading.approved
    }

    # 只有含实际签收范围的记录才算该侧已签收；空记录代表未交回。
    signed = {
        side
        for side in Side
        if (window, side) in receipts and receipts[(window, side)].items
    }
    active_conflicts: List[Conflict] = []
    valid: Dict[Side, Dict[PairKey, Reading]] = {side: {} for side in Side}
    missing: Dict[Side, List[PairKey]] = {side: [] for side in Side}

    for side in Side:
        receipt = receipts.get((window, side))
        if receipt is None:
            continue
        for key in sorted(receipt.items):
            edition = receipt.editions.get(key)
            if edition is None:
                missing[side].append(key)
                continue
            locator = (window, side, key, edition)
            if locator in blocked:
                # 同版冲突优先挂起待核，该键在本侧按缺报处理。
                active_conflicts.append(conflict_by_locator[locator])
                missing[side].append(key)
                continue
            current_edition = selected.get((window, side, key))
            if current_edition is None or edition != current_edition:
                # 签收版次与当前有效版次不同版：正式结果不引用，按缺报处理。
                missing[side].append(key)
                continue
            reading = readings_by_locator.get(locator)
            if reading is None:
                missing[side].append(key)
                continue
            valid[side][key] = reading

    pairs: List[Pair] = []
    if len(signed) == len(Side):
        shared = set(valid[Side.PRESSURE]) & set(valid[Side.TEMPERATURE])
        for key in sorted(shared):
            pressure_reading = valid[Side.PRESSURE][key]
            temperature_reading = valid[Side.TEMPERATURE][key]
            pairs.append(
                Pair(
                    specimen=key[0],
                    run=key[1],
                    window=window,
                    pressure=pressure_reading.value,
                    temperature=temperature_reading.value,
                    pressure_edition=pressure_reading.edition,
                    temperature_edition=temperature_reading.edition,
                )
            )
        # 两侧签收范围不一致：一侧有效而另一侧未签收的键计入对侧缺报。
        for side, other in (
            (Side.PRESSURE, Side.TEMPERATURE),
            (Side.TEMPERATURE, Side.PRESSURE),
        ):
            other_scope = receipts[(window, other)].items
            for key in sorted(valid[side]):
                if key not in other_scope and key not in missing[other]:
                    missing[other].append(key)

    return WindowReport(
        window=window,
        status=_window_status(window, signed, receipts, missing, active_conflicts),
        signed_sides=frozenset(signed),
        pairs=pairs,
        missing=missing,
        conflicts=active_conflicts,
        mean=two_d_mean(pairs),
        covariance=two_d_covariance(pairs),
    )


def _window_status(
    window: str,
    signed: Set[Side],
    receipts: Mapping[Tuple[str, Side], Receipt],
    missing: Mapping[Side, List[PairKey]],
    active_conflicts: Sequence[Conflict],
) -> WindowStatus:
    if not signed:
        return WindowStatus.OPEN
    if len(signed) < len(Side) or active_conflicts or any(missing.values()):
        return WindowStatus.PARTIAL
    scopes = {frozenset(receipts[(window, side)].items) for side in Side}
    if len(scopes) > 1:
        return WindowStatus.PARTIAL
    return WindowStatus.COMPLETE


def build_segment_report(
    readings: Sequence[Reading],
    receipts: Sequence[Receipt],
    windows: Optional[Sequence[str]] = None,
) -> "SegmentReport":
    """构建整段报告：逐窗正式结果 + 总体二维统计。

    windows 给出要评估的窗序列；缺省时取读数与签收记录中出现过的全部窗。
    没有任何签收的窗保持 OPEN，不发布；已签收的窗无论整段是否结毕都可
    单独发布与回查。
    """
    from .model import SegmentReport

    conflicts = find_conflicts(readings)
    receipt_index = _receipt_index(receipts)
    if windows is None:
        windows = sorted(
            {reading.window for reading in readings}
            | {receipt.window for receipt in receipts}
        )

    window_reports: Dict[str, WindowReport] = {}
    all_pairs: List[Pair] = []
    pairs_by_key: Dict[Tuple[str, PairKey], Pair] = {}
    publishable: List[str] = []

    for window in windows:
        report = build_window_report(window, readings, receipt_index, conflicts)
        window_reports[window] = report
        if report.signed_sides:
            publishable.append(window)
        for pair in report.pairs:
            all_pairs.append(pair)
            pairs_by_key[(window, (pair.specimen, pair.run))] = pair

    mean, covariance = overall_statistics(all_pairs)
    return SegmentReport(
        window_reports=window_reports,
        publishable_windows=publishable,
        pairs_by_key=pairs_by_key,
        mean=mean,
        covariance=covariance,
    )
