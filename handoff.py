#!/usr/bin/env python3
"""仓库根目录的 Huey 日报交接入口启动脚本，同时再导出公共 API。

命令行用法::

    ./handoff.py scenario
    ./handoff.py sources --state-dir daily_handoff_state
    ./handoff.py web --scenario

作为模块使用::

    import handoff
    service = handoff.DailyHandoffService('./state')
"""

from __future__ import annotations

import sys

from huey.contrib.daily_handoff import (  # noqa: F401
    DEFAULT_BATCH_NAME,
    BatchSource,
    DailyHandoffService,
    HandoffStore,
    InvalidBatchName,
    RunStatus,
    Settings,
    StopPoint,
    Trigger,
    dispatch,
    render_html,
    run_acceptance_scenario,
    serve,
)
from huey.contrib.daily_handoff.cli import main

if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
