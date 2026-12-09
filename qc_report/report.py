"""返修率日报的分组、统计与版次冻结。

本模块是无副作用的纯计算层：输入台账结算后的有效样本，输出不可变的
版次报表。分组资格（独列/剩余组）与返修值在同一个报表对象里一起冻结，
展开的分组行、折叠的系列合计、按登记号直查三者共用同一份快照。
"""

from dataclasses import dataclass, field
from typing import Optional

from .records import EffectiveSample

# 剩余组的型号标记；真实型号不会取这个值。
RESIDUAL_MODEL = None

DEFAULT_THRESHOLD = 5


@dataclass(frozen=True)
class GroupKey:
    """报表中的一个组。

    ``model is None`` 表示该系列的“剩余组”。
    """

    series: str
    model: Optional[str]

    @property
    def is_residual(self):
        return self.model is RESIDUAL_MODEL

    @property
    def standalone(self):
        return self.model is not RESIDUAL_MODEL

    @property
    def label(self):
        if self.is_residual:
            return f"{self.series}-剩余组"
        return f"{self.series}-{self.model}"


@dataclass(frozen=True)
class GroupStats:
    """一个组在某版次下的有效样本与返修统计。"""

    key: GroupKey
    denominator: int
    rework_count: int
    registrations: tuple = field(default_factory=tuple)

    @property
    def standalone(self):
        return not self.key.is_residual

    @property
    def rework_rate(self):
        if self.denominator == 0:
            return None
        return self.rework_count / self.denominator


@dataclass(frozen=True)
class SeriesReport:
    """一个系列在某版次下的完整公布结果。"""

    series: str
    threshold: int
    groups: tuple  # tuple[GroupStats]
    total_samples: int
    total_rework: int

    @property
    def total_rework_rate(self):
        if self.total_samples == 0:
            return None
        return self.total_rework / self.total_samples

    def group_for_model(self, model):
        """返回某型号在本版次实际落入的组（可能是剩余组）。"""
        for group in self.groups:
            if group.key.model == model:
                return group
        residual = self.residual_group()
        if residual is not None:
            return residual
        return None

    def residual_group(self):
        for group in self.groups:
            if group.key.is_residual:
                return group
        return None

    def standalone_models(self):
        return tuple(group.key.model for group in self.groups if group.standalone)


@dataclass(frozen=True)
class RegistrationView:
    """同一版次下按登记号直查到的口径。"""

    registration: str
    series: str
    model: Optional[str]
    is_rework: Optional[bool]
    effective: bool
    group: Optional[GroupKey]
    version: str
    stations: tuple = field(default_factory=tuple)


@dataclass(frozen=True)
class DailyReport:
    """一版签发后的完整日报，不可变。"""

    version: str
    issued_at: str
    threshold: int
    series_reports: tuple  # tuple[SeriesReport]
    registration_views: tuple  # tuple[RegistrationView]，含已签退登记号

    def series_report(self, series):
        for report in self.series_reports:
            if report.series == series:
                return report
        raise KeyError(f"series {series!r} not present in report {self.version!r}")

    def iter_group_rows(self):
        """展开视图：逐组公布分母、返修数与返修率。"""
        for series_report in self.series_reports:
            for group in series_report.groups:
                yield series_report, group

    def series_totals(self):
        """折叠视图：系列合计，可与各组人数逐一对回。"""
        return {
            report.series: (report.total_samples, report.total_rework)
            for report in self.series_reports
        }

    def find_registration(self, registration):
        """直接查询原登记号在本版次的资格与归属。"""
        for view in self.registration_views:
            if view.registration == registration:
                return view
        raise KeyError(f"registration {registration!r} not present in report")

    def group_members(self, series, model):
        key = GroupKey(series, model)
        for series_report in self.series_reports:
            if series_report.series != series:
                continue
            for group in series_report.groups:
                if group.key == key:
                    return group.registrations
        raise KeyError(f"group {key.label!r} not present in report")


def _group_samples(series, samples, threshold):
    """按门槛把一个系列的有效样本分进独列组或剩余组。"""
    by_model = {}
    for sample in samples:
        by_model.setdefault(sample.model, []).append(sample)

    standalone = []
    residual_samples = []
    for model in sorted(by_model):
        model_samples = sorted(by_model[model], key=lambda item: item.registration)
        if len(model_samples) >= threshold:
            standalone.append((model, model_samples))
        else:
            # 未达门槛的型号进入剩余组；已独列的型号不会出现在这里。
            residual_samples.extend(model_samples)

    groups = []
    for model, model_samples in standalone:
        groups.append(
            GroupStats(
                key=GroupKey(series, model),
                denominator=len(model_samples),
                rework_count=sum(1 for item in model_samples if item.is_rework),
                registrations=tuple(item.registration for item in model_samples),
            )
        )

    if residual_samples:
        residual_samples.sort(key=lambda item: (item.model, item.registration))
        groups.append(
            GroupStats(
                key=GroupKey(series, RESIDUAL_MODEL),
                denominator=len(residual_samples),
                rework_count=sum(1 for item in residual_samples if item.is_rework),
                registrations=tuple(item.registration for item in residual_samples),
            )
        )
    return tuple(groups)


def compute_report(
    effective_samples,
    all_registrations=(),
    *,
    version,
    issued_at,
    threshold=DEFAULT_THRESHOLD,
):
    """从有效样本快照计算一版不可变日报。

    Parameters
    ----------
    effective_samples:
        台账结算后的 :class:`EffectiveSample` 列表，重复入片已去重。
    all_registrations:
        台账中出现过的全部真实登记号（含最终被签退者），用于直查口径。
    version:
        版次号；分组资格与返修值在该版次一起冻结。
    issued_at:
        签发时点标识。
    threshold:
        独列门槛，默认五条独立核准样本。
    """
    samples_by_series = {}
    for sample in effective_samples:
        samples_by_series.setdefault(sample.series, []).append(sample)

    series_reports = []
    # 登记号 -> 有效样本，供直查视图复用
    sample_by_registration = {
        sample.registration: sample for sample in effective_samples
    }
    for series in sorted(samples_by_series):
        samples = samples_by_series[series]
        groups = _group_samples(series, samples, threshold)
        total_samples = sum(group.denominator for group in groups)
        total_rework = sum(group.rework_count for group in groups)
        # 系列合计必须与独立核准的原件对得回。
        assert total_samples == len(
            {(sample.registration) for sample in samples}
        )
        assert total_rework == sum(1 for sample in samples if sample.is_rework)
        series_reports.append(
            SeriesReport(
                series=series,
                threshold=threshold,
                groups=groups,
                total_samples=total_samples,
                total_rework=total_rework,
            )
        )

    registration_views = []
    group_index = {}
    for series_report in series_reports:
        for group in series_report.groups:
            for registration in group.registrations:
                group_index[registration] = group.key

    for registration in sorted(set(all_registrations) | set(group_index)):
        sample = sample_by_registration.get(registration)
        if sample is None:
            # 最后未获准（被签退且无有效补测）的登记号，不进任何分母。
            registration_views.append(
                RegistrationView(
                    registration=registration,
                    series="",
                    model=None,
                    is_rework=None,
                    effective=False,
                    group=None,
                    version=version,
                )
            )
        else:
            registration_views.append(
                RegistrationView(
                    registration=registration,
                    series=sample.series,
                    model=sample.model,
                    is_rework=sample.is_rework,
                    effective=True,
                    group=group_index[registration],
                    version=version,
                    stations=sample.stations,
                )
            )

    return DailyReport(
        version=version,
        issued_at=issued_at,
        threshold=threshold,
        series_reports=tuple(series_reports),
        registration_views=tuple(registration_views),
    )
