"""``huey.contrib.daily_report`` 兼容模块。

规范包是 :mod:`huey.contrib.daily_handoff`；这里把公共 API 原样
再导出，使 ``from huey.contrib.daily_report import DailyHandoffService``
之类的引用同样可用。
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
