"""双时态证据归属系统。

业务术语
--------
- 甲件（关系来件）：只携带关系号与测量时刻，不能单独证明具名组归属。
- 乙件（具名组授权件）：携带具名组、有效期与签发时刻，是唯一可支持归属段的
  批准文件；局部更正也是乙件，通过 ``corrects_doc_id`` 指向被更正件。
- 业务时间（valid/measured time）：事实在真实业务中成立的时间轴。
- 知会时间（issued/knowledge time）：资料签发、为仓方所知的时间轴。

两条时间轴相互独立，因此可以回答“按真实业务发生、并结合当时所知资料”的归属，
已发布的旧视图也可随时复核。
"""

from temporal_attribution.engine import materialize_relation
from temporal_attribution.ledger import Ledger, LoadResult
from temporal_attribution.model import (
    Authorization,
    DocKind,
    GroupWarrant,
    LoadEvent,
    RelationReport,
    Segment,
    SegmentStatus,
    Version,
)
from temporal_attribution.publisher import Publisher
from temporal_attribution.reload import Warehouse, canonical_version, reload_warehouse

__all__ = [
    "Authorization",
    "DocKind",
    "GroupWarrant",
    "Ledger",
    "LoadEvent",
    "LoadResult",
    "Publisher",
    "RelationReport",
    "Segment",
    "SegmentStatus",
    "Version",
    "Warehouse",
    "canonical_version",
    "materialize_relation",
    "reload_warehouse",
]
