"""可重开出件接续演示（aiosqlite 本地入口）。

业务映射：
- items/item_events  各区当前事实与只追加事件流（增量扫表的数据源）
- snapshot_facts     上一轮已发布、掉线后仍须保住的事实（含历史版 A=4）
- region_watermark   各区后续从哪个事件序号继续扫
- delivery_receipt   下游唯一回执台账，按回执号幂等、可按号重查
- report_run/report_line/region_totals  发布版与接续版报表
"""

from .engine import (
    DEFAULT_DB_PATH,
    ack_receipt,
    build_continuity_report,
    get_facts,
    get_receipt,
    get_report,
    get_watermarks,
    list_reports,
    open_db,
    publish_facts,
    register_receipt,
    save_watermark,
)
from .schema import init_schema
from .scenario import run_scenario

__all__ = [
    "DEFAULT_DB_PATH",
    "ack_receipt",
    "build_continuity_report",
    "get_facts",
    "get_receipt",
    "get_report",
    "get_watermarks",
    "init_schema",
    "list_reports",
    "open_db",
    "publish_facts",
    "register_receipt",
    "run_scenario",
    "save_watermark",
]
