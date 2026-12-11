"""Huey 日报交接（Daily Report Handoff）子系统。

面向「操作员显式提交」与「晨班周期调度」两种触发，提供：

* 追加式交接台账与重放查询（:class:`HandoffStore` /
  :class:`HandoffLedger`）；
* 真实 Huey 任务动作留痕（信号接收器）；
* 可读日报成品与来源/失败回执；
* 登记端领取与签收（含签收丢失故障注入）；
* 严格口径的成品来源清单与停止位置审计；
* 命令行与标准库网页交接入口。

典型用法::

    from huey.contrib.daily_handoff import DailyHandoffService

    service = DailyHandoffService('./handoff-state')
    run_id = service.submit_manual(
        batch_name='晨班', logical_date='2026-12-11', issue_no='17D')
    service.drain()
    print(service.source_entries())

命令行::

    python -m huey.contrib.daily_handoff scenario
    python -m huey.contrib.daily_handoff sources
    python -m huey.contrib.daily_handoff web
"""

from __future__ import annotations

from .clock import Clock, FixedClock
from .constants import (
    DEFAULT_BATCH_NAME,
    BatchSource,
    EventKind,
    ReceiptType,
    RunStatus,
    StopPoint,
    Trigger,
)
from .errors import (
    AmbiguousReportError,
    DailyHandoffError,
    InvalidBatchName,
    UnknownRunError,
)
from .ledger import HandoffLedger, HandoffStore, sha256_file
from .records import (
    ArtifactView,
    PublicationView,
    ReceiptView,
    RejectionView,
    ReportDocument,
    RunView,
)
from .registry import RegistrationSide, RegistryClient
from .scenario import (
    O1_RUN_ID,
    P1_RUN_ID,
    P2_RUN_ID,
    P3_RUN_ID,
    ScenarioResult,
    build_scenario_service,
    run_acceptance_scenario,
)
from .service import DailyHandoffService
from .settings import Settings
from .web import ServerThread, build_handler, dispatch, render_html, serve

__version__ = '1.0.0'

__all__ = [
    '__version__',
    'DEFAULT_BATCH_NAME',
    'Trigger',
    'BatchSource',
    'EventKind',
    'ReceiptType',
    'RunStatus',
    'StopPoint',
    'Clock',
    'FixedClock',
    'DailyHandoffError',
    'InvalidBatchName',
    'AmbiguousReportError',
    'UnknownRunError',
    'HandoffLedger',
    'HandoffStore',
    'sha256_file',
    'ArtifactView',
    'PublicationView',
    'ReceiptView',
    'RejectionView',
    'ReportDocument',
    'RunView',
    'RegistrationSide',
    'RegistryClient',
    'DailyHandoffService',
    'Settings',
    'ScenarioResult',
    'run_acceptance_scenario',
    'build_scenario_service',
    'O1_RUN_ID',
    'P1_RUN_ID',
    'P2_RUN_ID',
    'P3_RUN_ID',
    'render_html',
    'build_handler',
    'dispatch',
    'serve',
    'ServerThread',
]
