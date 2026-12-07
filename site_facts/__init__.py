"""站点事实库（Site Fact Store）——基于本机 sqlite-utils 的维度归属收口实现。

两条业务工作流接到同一个维度查询入口：

* 日常入仓：:func:`site_facts.workflows.ingest_event` 逐行入仓并出日常回单
  （事实 ID、实际采用的归属、是否待补）；
* 补历史维度后重算：:func:`site_facts.workflows.recompute_site` /
  :func:`site_facts.workflows.recompute_all` 按站点批处理重算当前归属。

维度归属统一走 :func:`site_facts.dimensions.resolve_dimension`，按
``站点 + 半开时段 [valid_from, valid_to)`` 选择有效维度；同一生效段被更正时，
当前视图取证据版次最高的新段，而已签发报表通过
``report_attribution`` 冻结快照继续读取原来采用的对象。

完整题面情景的可执行核验见 ``python -m site_facts.scenario``；
收拢前后的短例对照见 ``examples/compare_consolidation.py``。
"""

from __future__ import annotations

from .dimensions import DIMENSION_MATCH_SQL, resolve_dimension
from .store import SCHEMA_SQL, connect, init_schema
from .workflows import (
    add_dimension,
    attribution_count,
    attribution_rows,
    get_report_book,
    ingest_event,
    issue_report,
    night_review,
    recompute_all,
    recompute_site,
)

__all__ = [
    "DIMENSION_MATCH_SQL",
    "resolve_dimension",
    "SCHEMA_SQL",
    "connect",
    "init_schema",
    "add_dimension",
    "attribution_count",
    "attribution_rows",
    "get_report_book",
    "ingest_event",
    "issue_report",
    "night_review",
    "recompute_all",
    "recompute_site",
]

__version__ = "1.0.0"
