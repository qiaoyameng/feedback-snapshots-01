"""基于真实 joblib 调度的质检日报版本化调度器。

两个无副作用的纯函数被 :class:`joblib.Memory` 缓存，并用
:class:`joblib.Parallel` 在 loky 后端上按系列并行调度：

1. ``_build_ledger_payload``：测量原件/补测 -> 台账结算后的有效样本；
2. ``_build_series_report``：单系列有效样本 -> 门槛分组与返修统计。

缓存键完全来自输入内容：只改系列 X 的测量时，其它系列的输入哈希不变，
既不会重跑台账也不会重跑分组；某系列历史缓存缺项时只补算该系列。
每次 publish 返回的 :class:`RunReceipt` 分两阶段明确区分“命中缓存”和
“实际重算”。
"""

from dataclasses import dataclass, field

from joblib import Memory, Parallel, delayed

from .records import EffectiveSample, RecheckLedger
from .report import (
    DEFAULT_THRESHOLD,
    GroupKey,
    GroupStats,
    SeriesReport,
    compute_report,
)

CACHE_HIT = "cache_hit"
CACHE_MISS = "cache_miss"
FORCED = "forced"


def _build_ledger_payload(measurements):
    """结算台账，返回稳定的可哈希负载。

    返回 ``(有效样本元组, 全部登记号元组)``。样本字段全部是基本类型，
    保证 joblib 在 loky 子进程里算出的参数哈希与主进程一致。
    """
    ledger = RecheckLedger(measurements)
    samples = tuple(
        (
            sample.registration,
            sample.series,
            sample.model,
            sample.is_rework,
            sample.sequence,
            tuple(sample.stations),
            sample.note,
        )
        for sample in ledger.effective_records()
    )
    return samples, tuple(ledger.registrations())


def _build_series_report(series, ledger_payload, threshold):
    """单系列分组计算，结果只取决于系列名、台账负载与门槛。"""
    samples, _ = ledger_payload
    model_counts = {}
    rework_counts = {}
    members = {}
    for registration, _sample_series, model, is_rework, _seq, _stations, _note in (
        samples
    ):
        model_counts[model] = model_counts.get(model, 0) + 1
        rework_counts[model] = rework_counts.get(model, 0) + (
            1 if is_rework else 0
        )
        members.setdefault(model, []).append(registration)

    groups = []
    residual_registrations = []
    residual_rework = 0
    for model in sorted(model_counts):
        registrations = tuple(sorted(members[model]))
        if model_counts[model] >= threshold:
            groups.append(
                GroupStats(
                    key=GroupKey(series, model),
                    denominator=model_counts[model],
                    rework_count=rework_counts[model],
                    registrations=registrations,
                )
            )
        else:
            residual_registrations.extend(registrations)
            residual_rework += rework_counts[model]

    if residual_registrations:
        groups.append(
            GroupStats(
                key=GroupKey(series, None),
                denominator=len(residual_registrations),
                rework_count=residual_rework,
                registrations=tuple(sorted(residual_registrations)),
            )
        )

    return SeriesReport(
        series=series,
        threshold=threshold,
        groups=tuple(groups),
        total_samples=sum(group.denominator for group in groups),
        total_rework=sum(group.rework_count for group in groups),
    )


def _forced_call(cached_func, *args):
    """在 worker 里强制重算一个 Memory 缓存函数，只回传结果本体。"""
    output, _metadata = cached_func.call(*args)
    return output


@dataclass(frozen=True)
class RunReceipt:
    """一次 publish 中某个系列的调度回执。"""

    version: str
    series: str
    status: str  # "computed" 至少一阶段重算 | "cache_hit" 全程命中
    ledger_stage: str  # cache_miss | cache_hit | forced
    grouping_stage: str  # cache_miss | cache_hit | forced
    backend: str
    denominator: int
    rework_count: int
    groups: tuple = field(default_factory=tuple)

    @property
    def recomputed(self):
        return self.status == "computed"


class QcReportScheduler:
    """按系列缓存、并行计算并按版次冻结日报的调度器。"""

    def __init__(
        self,
        location,
        *,
        threshold=DEFAULT_THRESHOLD,
        n_jobs=2,
        backend="loky",
        verbose=0,
    ):
        self.memory = Memory(location=location, verbose=verbose)
        self.threshold = threshold
        self.n_jobs = n_jobs
        self.backend = backend
        self._cached_ledger = self.memory.cache(_build_ledger_payload)
        self._cached_series = self.memory.cache(_build_series_report)
        # 版次档案：版次 -> 已签发的不可变日报。
        self._versions = {}
        self._last_receipts = ()

    def publish(self, series_measurements, version, issued_at, *, force=()):
        """计算并签发一版日报。

        Parameters
        ----------
        series_measurements:
            ``{系列: Measurement 列表}``。
        version:
            版次号。同一版次内分组资格与返修值一起冻结。
        issued_at:
            签发时点标识。
        force:
            强制重算的系列集合（两阶段都忽略缓存）。
        """
        if version in self._versions:
            raise ValueError(f"version {version!r} already issued")
        forced = set(force)

        normalized = {
            series: tuple(measurements)
            for series, measurements in series_measurements.items()
        }

        # 主进程先逐系列结算台账并判定两阶段缓存状态，生成回执依据。
        payloads = {}
        stage_marks = []
        for series in sorted(normalized):
            measurements = normalized[series]
            if series in forced:
                payload = self._cached_ledger.call(measurements)[0]
                ledger_stage = FORCED
            elif self._cached_ledger.check_call_in_cache(measurements):
                payload = self._cached_ledger(measurements)
                ledger_stage = CACHE_HIT
            else:
                payload = self._cached_ledger(measurements)
                ledger_stage = CACHE_MISS
            payloads[series] = payload

            if series in forced:
                grouping_stage = FORCED
            elif self._cached_series.check_call_in_cache(
                series, payload, self.threshold
            ):
                grouping_stage = CACHE_HIT
            else:
                grouping_stage = CACHE_MISS
            stage_marks.append((series, ledger_stage, grouping_stage))

        # 真实并行调度：每个系列一个独立任务，任务本身也是 Memory 缓存函数，
        # loky worker 与主进程共用同一份磁盘缓存。
        tasks = []
        for series, ledger_stage, grouping_stage in stage_marks:
            payload = payloads[series]
            if ledger_stage == FORCED or grouping_stage == FORCED:
                tasks.append(
                    delayed(_forced_call)(
                        self._cached_series, series, payload, self.threshold
                    )
                )
            else:
                tasks.append(
                    delayed(self._cached_series)(
                        series, payload, self.threshold
                    )
                )
        series_reports = Parallel(n_jobs=self.n_jobs, backend=self.backend)(tasks)

        # 用同一份纯函数在主进程组装冻结日报，并与并行缓存结果逐系列对账。
        all_samples = []
        all_registrations = set()
        for series, payload in payloads.items():
            samples, registrations = payload
            for (
                registration,
                sample_series,
                model,
                is_rework,
                sequence,
                stations,
                note,
            ) in samples:
                all_samples.append(
                    EffectiveSample(
                        registration=registration,
                        series=sample_series,
                        model=model,
                        is_rework=is_rework,
                        sequence=sequence,
                        stations=tuple(stations),
                        note=note,
                    )
                )
            all_registrations.update(registrations)

        report = compute_report(
            all_samples,
            sorted(all_registrations),
            version=version,
            issued_at=issued_at,
            threshold=self.threshold,
        )

        run_receipts = []
        frozen_by_series = {item.series: item for item in report.series_reports}
        for (series, ledger_stage, grouping_stage), series_report in zip(
            stage_marks, series_reports
        ):
            # 并行 worker 的缓存结果必须与主进程纯函数结果完全一致。
            assert frozen_by_series[series] == series_report, (
                f"parallel cached result diverges for series {series!r}"
            )
            recomputed = ledger_stage != CACHE_HIT or grouping_stage != CACHE_HIT
            run_receipts.append(
                RunReceipt(
                    version=version,
                    series=series,
                    status="computed" if recomputed else CACHE_HIT,
                    ledger_stage=ledger_stage,
                    grouping_stage=grouping_stage,
                    backend=self.backend,
                    denominator=series_report.total_samples,
                    rework_count=series_report.total_rework,
                    groups=tuple(
                        (group.key.label, group.denominator, group.rework_count)
                        for group in series_report.groups
                    ),
                )
            )

        self._versions[version] = report
        self._last_receipts = tuple(run_receipts)
        return report, tuple(run_receipts)

    @property
    def receipts(self):
        """最近一次 publish 的逐系列调度回执。"""
        return self._last_receipts

    def receipt_for(self, series):
        for receipt in self._last_receipts:
            if receipt.series == series:
                return receipt
        raise KeyError(f"no receipt for series {series!r}")

    def get_version(self, version):
        """取回过去已签发的版次，独立查看其剩余组、分母与结果。"""
        return self._versions[version]

    def versions(self):
        return tuple(sorted(self._versions))

    def clear_series_cache(self, series, measurements):
        """精确保留其它系列，只删某系列的台账与分组历史缓存项。

        已签发版次留在内存档案中，不受缓存清理影响。
        """
        measurements = tuple(measurements)
        ledger_args_id = self._cached_ledger._get_args_id(measurements)
        self._cached_ledger.store_backend.clear_item(
            (self._cached_ledger.func_id, ledger_args_id)
        )

        payload = _build_ledger_payload(measurements)
        series_args_id = self._cached_series._get_args_id(
            series, payload, self.threshold
        )
        self._cached_series.store_backend.clear_item(
            (self._cached_series.func_id, series_args_id)
        )
