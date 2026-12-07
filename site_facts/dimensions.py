"""维度归属的唯一查询入口。

收拢前，“日常逐行入仓”和“夜间按站点批处理重算”各自内联了一份
``站点 + 半开时段`` 的维度查询，谓词稍有漂移就会让两条工作线给出不同归属。
收拢后两条工作线都调用 :func:`resolve_dimension`，SQL 只在此处维护一份。

半开时段语义：``[valid_from, valid_to)`` —— 起点时刻包含、终点时刻不包含；
``valid_to IS NULL`` 表示向右开放。同一生效段收到更正（修订单）时，新旧证据行
时段重叠，当前视图按证据版次 ``rev DESC`` 取最新一行（``rowid`` 作并列兜底）；
已签发报表不查这里，而是读 ``report_attribution`` 的冻结快照。
"""

from __future__ import annotations

from typing import Any, Optional

from sqlite_utils import Database

#: 收拢后的规范维度查询（两条业务线共用的唯一事实来源）。
DIMENSION_MATCH_SQL = """
SELECT
    dim_id,
    site,
    object_name,
    valid_from,
    valid_to,
    rev,
    source,
    note,
    received_at
FROM dim_segment
WHERE site = :site
  AND valid_from <= :event_time
  AND (valid_to IS NULL OR :event_time < valid_to)
ORDER BY rev DESC, rowid DESC
LIMIT 1
"""


def resolve_dimension(
    db: Database, site: str, event_time: str
) -> Optional[dict[str, Any]]:
    """返回事件时刻在该站点实际有效的维度段；没有任何符合时段的段时返回 ``None``。

    返回的字典即 ``dim_segment`` 的一行（含 ``dim_id`` / ``object_name`` /
    ``rev`` 等）。调用方据此生成回单与当前归属；``None`` 表示该事实“待补维度”。
    """
    rows = list(
        db.query(
            DIMENSION_MATCH_SQL,
            {"site": site, "event_time": event_time},
        )
    )
    return rows[0] if rows else None
