"""可复算班报出件（aiosqlite）。

模块组成：
- ``timeutil``：带偏移墙钟 -> UTC  instant，半开区间口径；
- ``domain``：纯函数班别归属与重算，不依赖数据库；
- ``schema`` / ``storage``：aiosqlite 表结构、不可变报表触发器；
- ``seed``：题面两幕场景的确定性基础数据与旧四列 CSV 导入；
- ``scenario``：更正单、补签、读者并发等时间线动作；
- ``artifacts``：CSV / JSON 出件；
- ``verify``：可独立复跑的 invariant 检查；
- ``demo`` / ``cli``：一键重建、出件、校验。
"""

from .domain import Line, Window, assign_window, recompute_station, utc_sorted
from .storage import DEFAULT_DB_PATH, LEGACY_CSV_PATH, OUTPUT_DIR, connect_db

__all__ = [
    "Line",
    "Window",
    "assign_window",
    "recompute_station",
    "utc_sorted",
    "DEFAULT_DB_PATH",
    "LEGACY_CSV_PATH",
    "OUTPUT_DIR",
    "connect_db",
]

__version__ = "1.0.0"
