"""班次 Gauge 对账与版本化透视/明细报告。

口径一句话：**按签认值的真实有效时长加权，不按抓取行数平均；停采不记
零；多源同值合并计一次，多源相冲留并列待核；跨班区间按班界真实归属
拆分；每一版透视与明细快照落盘、可独立重开与自证。**

典型用法::

    from gauge_shift import (
        InputBundle, Shift, Reading, StopInterval, ReportStore, reconcile,
    )

    bundle = InputBundle(shifts=[Shift("day", at(8), at(9))], readings=[...])
    result = reconcile(bundle)
    saved = ReportStore("./gauge_report_store").save(bundle, result)
    reopened = ReportStore("./gauge_report_store").open(saved.version_id)
    assert reopened.verify().ok

命令行::

    python -m gauge_shift demo
    python -m gauge_shift build --input examples/shift_inputs.json --store ./store
    python -m gauge_shift show --store ./store --version v0001 --detail
    python -m gauge_shift verify --store ./store
"""

from .demo import (
    canonical_bundle,
    conflict_bundle,
    cross_shift_bundle,
    duplicate_source_bundle,
    resolved_bundle,
    run_demo,
)
from .legacy import RawRow, naive_row_average
from .model import (
    Confirmation,
    DeviceShiftReport,
    EvidenceItem,
    InputBundle,
    PendingInterval,
    Reading,
    ReconciliationResult,
    Segment,
    SegmentStatus,
    Shift,
    Source,
    StopInterval,
    ShiftReport,
)
from .reconcile import Reconciler, reconcile
from .report import ReportVersion, VerifyResult
from .store import ReportStore, SavedVersion, open_version, save_version
from .timeutil import mixed_number_zh, parse_fraction

__all__ = [
    "Confirmation",
    "DeviceShiftReport",
    "EvidenceItem",
    "InputBundle",
    "PendingInterval",
    "RawRow",
    "Reading",
    "ReconciliationResult",
    "Reconciler",
    "ReportStore",
    "ReportVersion",
    "SavedVersion",
    "Segment",
    "SegmentStatus",
    "Shift",
    "ShiftReport",
    "Source",
    "StopInterval",
    "VerifyResult",
    "canonical_bundle",
    "conflict_bundle",
    "cross_shift_bundle",
    "duplicate_source_bundle",
    "mixed_number_zh",
    "naive_row_average",
    "open_version",
    "parse_fraction",
    "reconcile",
    "resolved_bundle",
    "run_demo",
    "save_version",
]

__version__ = "1.0.0"
