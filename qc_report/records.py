"""测量记录、审核状态与补测台账。

一条测量以 ``(登记号, 站点)`` 为入片身份：同一来件在两个站点重复入片时，
两条入片共享同一个真实登记号，合并后仍只算一个有效样本，且该登记号不会
因为重复出现而被重复计数、更不会因此跨过独列门槛。

同一登记号若有通过审核的补测（补测签订），补测记录更新原记录；被签退的
记录（无论原件还是补测）不进入有效样本。
"""

from dataclasses import dataclass, field
from enum import Enum


class ReviewStatus(str, Enum):
    """审核结论。"""

    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True)
class Measurement:
    """一次入片测量。

    Attributes
    ----------
    registration:
        真实登记号。重复入片时各站点必须沿用同一号码。
    series:
        设备系列，例如 ``"X"``。
    model:
        设备型号，例如 ``"Q"``。
    is_rework:
        是否返修（返修值）。明确零返修记为 ``False``，仍是一个有效样本。
    sequence:
        同一登记号的测量次序，补测次序严格大于原件，用于“以新替旧”。
    station:
        入片站点。同号多站属于重复入片，不增加样本数。
    status:
        审核状态，只有通过审核的记录才可能成为有效样本。
    note:
        可选备注，例如原件、补测、签退原因。
    """

    registration: str
    series: str
    model: str
    is_rework: bool = False
    sequence: int = 0
    station: str = "main"
    status: ReviewStatus = ReviewStatus.APPROVED
    note: str = ""


@dataclass(frozen=True)
class EffectiveSample:
    """台账中一个真实登记号对应的最终有效样本。"""

    registration: str
    series: str
    model: str
    is_rework: bool
    sequence: int
    stations: tuple = field(default_factory=tuple)
    note: str = ""


class RecheckLedger:
    """登记号台账：负责补测更新、签退剔除与重复入片去重。

    台账只认“最后获准的事实”：

    - 被签退的登记号没有有效样本，除非之后又有通过审核的补测将其恢复。
    - 通过审核的补测按更高次序替换同一登记号的旧记录。
    - 同一登记号在多个站点的入片合并为一个样本，保留真实原号码。
    """

    def __init__(self, measurements=None):
        # registration -> 通过审核的最新记录（按 sequence 取胜）
        self._approved = {}
        # registration -> 见过的全部记录，便于直接查询原登记
        self._history = {}
        for measurement in measurements or ():
            self.add(measurement)

    def add(self, measurement):
        """登记一条测量（原件或补测），返回当前有效记录或 ``None``。"""
        if not isinstance(measurement, Measurement):
            raise TypeError("measurement must be a Measurement instance")
        history = self._history.setdefault(measurement.registration, [])
        history.append(measurement)

        if measurement.status is not ReviewStatus.APPROVED:
            # 签退本身不写入有效表；若签退的是当前有效原件，则该登记号失效。
            current = self._approved.get(measurement.registration)
            if current is not None and measurement.sequence >= current.sequence:
                del self._approved[measurement.registration]
            return self._approved.get(measurement.registration)

        current = self._approved.get(measurement.registration)
        if current is None or measurement.sequence >= current.sequence:
            self._approved[measurement.registration] = measurement
        return self._approved.get(measurement.registration)

    def effective_records(self):
        """按登记号去重后的最终有效样本，登记号升序，结果确定。"""
        samples = []
        for registration in sorted(self._approved):
            measurement = self._approved[registration]
            stations = tuple(
                sorted(
                    {
                        item.station
                        for item in self._history[registration]
                        if item.status is ReviewStatus.APPROVED
                    }
                )
            )
            samples.append(
                EffectiveSample(
                    registration=registration,
                    series=measurement.series,
                    model=measurement.model,
                    is_rework=measurement.is_rework,
                    sequence=measurement.sequence,
                    stations=stations,
                    note=measurement.note,
                )
            )
        return samples

    def history_of(self, registration):
        """直接查询某登记号的全部原始入片记录（含签退与各站点）。"""
        return list(self._history.get(registration, ()))

    def registrations(self):
        """台账中出现过的全部真实登记号（含已失效者）。"""
        return sorted(self._history)

    def effective_registrations(self):
        """当前仍有效的真实登记号。"""
        return sorted(self._approved)

    def __len__(self):
        return len(self._approved)


def consolidate(measurements):
    """便捷函数：从原始测量列表直接得到有效样本列表。"""
    return RecheckLedger(measurements).effective_records()
