"""供真实 Huey 消费者加载的应用入口。

运行方式（仓库根目录）::

    .venv/bin/huey_consumer qc_daily.huey_app.huey -w 1

或::

    .venv/bin/python -m qc_daily.cli consumer

场景演示与测试默认使用与 Worker 完全相同的 ``dequeue -> execute``
循环在进程内确定性排空；本模块证明同一组任务也能由独立消费者进程执行。
"""

from __future__ import annotations

import os
from pathlib import Path

from .core import DB_NAME, DEFAULT_RUNTIME_DIR, make_huey
from .tasks import register_tasks

_runtime = Path(os.environ.get("QC_DAILY_RUNTIME", str(DEFAULT_RUNTIME_DIR)))
_runtime.mkdir(parents=True, exist_ok=True)

huey = make_huey(_runtime / DB_NAME)
tasks = register_tasks(huey)

# 便于 ``from qc_daily.huey_app import compute_trial`` 式引用。
register_confirmed_fact = tasks.register_confirmed_fact
compute_trial = tasks.compute_trial
register_credential = tasks.register_credential
ingest_handover = tasks.ingest_handover
record_official_switch = tasks.record_official_switch
build_official_export = tasks.build_official_export
build_trial_export = tasks.build_trial_export
assemble_daily_report = tasks.assemble_daily_report
