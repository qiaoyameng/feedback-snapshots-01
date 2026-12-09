"""基于 joblib 的窗口签收流水线。

缓存语义（对应签收 / 补测规则）：
- 每个窗的解析结果由 ``joblib.Memory`` 按材料签名缓存。已结窗再次回查
  直接命中磁盘缓存，不进入当前分片的待配集合；只有材料真实变更（含单侧
  获准补测）才会使该窗失效重算，且补测只改它那一侧。
- ``Parallel(return_as="generator_unordered")`` 把各窗作为独立任务派发，
  完成顺序与切片布局无关；汇总时按声明的窗序排列，最终依据只取决于各窗
  两侧的实际签收范围。
"""

from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from joblib import Memory, Parallel, delayed
from joblib import hash as joblib_hash

from .engine import (
    _receipt_index,
    build_window_report,
    find_conflicts,
)
from .model import (
    Pair,
    PairKey,
    Reading,
    Receipt,
    SegmentReport,
    Side,
    WindowReport,
    WindowStatus,
)
from .stats import overall_statistics


@dataclass(frozen=True)
class WindowMaterial:
    """一个窗的全部待配材料：该窗读数与两侧签收记录。"""

    window: str
    readings: Tuple[Reading, ...]
    receipts: Tuple[Receipt, ...]


def material_signature(material: WindowMaterial) -> str:
    """材料内容签名；任一侧读数或签收变化都会改变签名。"""
    payload = (
        material.window,
        tuple(
            (
                reading.specimen,
                reading.run,
                reading.side.value,
                reading.value,
                reading.edition,
                reading.approved,
            )
            for reading in sorted(
                material.readings,
                key=lambda reading: (
                    reading.side.value,
                    reading.specimen,
                    reading.run,
                    reading.edition,
                ),
            )
        ),
        tuple(
            (
                receipt.side.value,
                tuple(sorted(receipt.items)),
                tuple(sorted(receipt.editions.items())),
            )
            for receipt in sorted(
                material.receipts, key=lambda receipt: receipt.side.value
            )
        ),
    )
    return joblib_hash(payload)


def _process_window(
    window: str,
    signature: str,
    readings: Tuple[Reading, ...],
    receipts: Tuple[Receipt, ...],
) -> WindowReport:
    """缓存单元：单个窗的签收解析。冲突定位天然限定在窗内。

    ``signature`` 不参与计算，只作为 Memory 缓存键的一部分，使材料内容
    变化（含单侧补测）必然产生缓存未命中。
    """
    del signature
    conflicts = find_conflicts(readings)
    return build_window_report(
        window,
        list(readings),
        _receipt_index(receipts),
        conflicts,
    )


def remeasure_side(
    material: WindowMaterial,
    side: Side,
    specimen: str,
    run: str,
    value: float,
    edition: int,
    *,
    approved: bool = True,
) -> WindowMaterial:
    """对单侧追加补测读数（更高版次），另一侧材料原样保留。

    未获准补测以 ``approved=False`` 进入材料但不会被引擎采信。
    """
    replacement = Reading(
        specimen=specimen,
        run=run,
        side=side,
        window=material.window,
        value=value,
        edition=edition,
        approved=approved,
    )
    return WindowMaterial(
        window=material.window,
        readings=material.readings + (replacement,),
        receipts=material.receipts,
    )


class ReportingPipeline:
    """按窗独立缓存、乱序派发并汇总的报告流水线。"""

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        n_jobs: int = 1,
        batch_size="auto",
        verbose: int = 0,
    ):
        self.memory = Memory(location=cache_dir, verbose=verbose)
        self.n_jobs = n_jobs
        self.batch_size = batch_size
        self._cached_process = self.memory.cache(_process_window)

    def is_cached(self, material: WindowMaterial) -> bool:
        """该窗材料是否已有可回查的缓存（已结窗回查的判定入口）。"""
        return self._cached_process.check_call_in_cache(
            material.window,
            material_signature(material),
            tuple(material.readings),
            tuple(material.receipts),
        )

    def iter_window_reports(
        self, materials: Sequence[WindowMaterial]
    ) -> Iterable[Tuple[str, WindowReport]]:
        """乱序产出 (窗, 报告)；先完成的窗先返回，与输入切片顺序无关。"""
        tasks = [
            delayed(self._cached_process)(
                material.window,
                material_signature(material),
                tuple(material.readings),
                tuple(material.receipts),
            )
            for material in materials
        ]
        unordered = Parallel(
            n_jobs=self.n_jobs,
            batch_size=self.batch_size,
            return_as="generator_unordered",
        )(tasks)
        for report in unordered:
            yield report.window, report

    def run(
        self,
        materials: Mapping[str, WindowMaterial],
        window_order: Optional[Sequence[str]] = None,
    ) -> SegmentReport:
        """汇总整段报告，输出顺序固定为 ``window_order``（缺省按窗名）。"""
        order = list(window_order) if window_order is not None else sorted(materials)
        ordered_materials = [materials[window] for window in order]

        arrived: Dict[str, WindowReport] = {}
        for window, report in self.iter_window_reports(ordered_materials):
            arrived[window] = report

        window_reports: Dict[str, WindowReport] = {}
        all_pairs: List[Pair] = []
        pairs_by_key: Dict[Tuple[str, PairKey], Pair] = {}
        publishable: List[str] = []

        for window in order:
            report = arrived.get(window)
            if report is None:
                report = WindowReport(
                    window=window,
                    status=WindowStatus.OPEN,
                    signed_sides=frozenset(),
                    pairs=[],
                    missing={side: [] for side in Side},
                    conflicts=[],
                    mean=None,
                    covariance=None,
                )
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
