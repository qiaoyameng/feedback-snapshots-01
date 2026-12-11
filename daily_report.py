"""兼容入口：``daily_report`` 即 Huey 日报交接子系统。

规范实现位于 :mod:`huey.contrib.daily_handoff`，顶层别名包为
:mod:`dailyhandoff`。本模块仅做再导出，便于以「日报（daily report）」
命名直接引用交接 API。
"""

from __future__ import annotations

from dailyhandoff import *  # noqa: F401,F403
from dailyhandoff import (  # noqa: F401
    DEFAULT_BATCH_NAME,
    AmbiguousReportError,
    ArtifactView,
    BatchSource,
    Clock,
    DailyHandoffError,
    DailyHandoffService,
    EventKind,
    FixedClock,
    HandoffLedger,
    HandoffStore,
    InvalidBatchName,
    O1_RUN_ID,
    P1_RUN_ID,
    P2_RUN_ID,
    P3_RUN_ID,
    PublicationView,
    ReceiptType,
    ReceiptView,
    RegistrationSide,
    RegistryClient,
    RejectionView,
    ReportDocument,
    RunStatus,
    RunView,
    ScenarioResult,
    ServerThread,
    Settings,
    StopPoint,
    Trigger,
    UnknownRunError,
    build_handler,
    build_scenario_service,
    dispatch,
    render_html,
    run_acceptance_scenario,
    serve,
    sha256_file,
)

__all__ = [
    'DailyHandoffService', 'HandoffStore', 'HandoffLedger', 'Settings',
    'run_acceptance_scenario', 'ScenarioResult', 'build_scenario_service',
    'render_html', 'build_handler', 'dispatch', 'serve', 'ServerThread',
    'RegistrationSide', 'RegistryClient', 'Trigger', 'BatchSource',
    'RunStatus', 'StopPoint', 'ReceiptType', 'EventKind',
    'InvalidBatchName', 'AmbiguousReportError', 'UnknownRunError',
    'DailyHandoffError', 'DEFAULT_BATCH_NAME', 'Clock', 'FixedClock',
    'ArtifactView', 'ReceiptView', 'PublicationView', 'RejectionView',
    'ReportDocument', 'RunView', 'sha256_file',
    'O1_RUN_ID', 'P1_RUN_ID', 'P2_RUN_ID', 'P3_RUN_ID',
]
