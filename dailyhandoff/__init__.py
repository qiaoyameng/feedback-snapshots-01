"""顶层别名包：``import dailyhandoff`` 等价于
``from huey.contrib.daily_handoff import ...``。

规范实现位于 ``huey.contrib.daily_handoff``（随 Huey 包可编辑安装）；
本包仅做再导出，方便以应用名直接引用交接入口。
"""

from __future__ import annotations

from huey.contrib.daily_handoff import *  # noqa: F401,F403
from huey.contrib.daily_handoff import (  # noqa: F401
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

__version__ = '1.0.0'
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
    'O1_RUN_ID', 'P1_RUN_ID', 'P2_RUN_ID', 'P3_RUN_ID', '__version__',
]
