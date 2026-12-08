"""验收性能：百万条历史、极短范围改签的增量重发布。

指标
----
- 增量重发布耗时不超过整卷全量发布的四分之一；
- 增量发布期间的额外分配峰值不超过 64 MiB；
- 新旧两个版本可并存查询，旧版本结论保持不变。

数据集为一百万份原始来件（甲/乙两类），分布在 20 万个关系上；改签只触及
其中一个关系，因此重算范围相对于整卷极短。规模可用环境变量
``ATTR_PERF_SCALE`` 覆盖来件总数，默认一百万。
"""

from __future__ import annotations

import os
import sys
import time
import tracemalloc
from datetime import datetime, timedelta

import pytest

from temporal_attribution import (
    GroupWarrant,
    Ledger,
    Publisher,
    RelationReport,
    SegmentStatus,
)

T0 = datetime(2026, 6, 1)
H = timedelta(hours=1)
PEAK_LIMIT_BYTES = 64 * 1024 * 1024
TOTAL_DOCS = int(os.environ.get("ATTR_PERF_SCALE", "1_000_000"))
DOCS_PER_RELATION = 5
RELATION_COUNT = TOTAL_DOCS // DOCS_PER_RELATION

pytestmark = pytest.mark.performance


def _build_million_record_ledger(total_docs: int) -> Ledger:
    relation_count = total_docs // DOCS_PER_RELATION
    ledger = Ledger(authorized_sources=frozenset({"registry"}))
    group_a = sys.intern("甲组")
    group_b = sys.intern("乙组")
    source = sys.intern("registry")
    telemetry = sys.intern("telemetry")
    # 测量/有效期时刻在整卷中只有少量取值，预计算后跨关系共享引用
    clock = {hour: T0 + hour * H for hour in range(8)}

    for index in range(relation_count):
        relation_id = sys.intern(f"R-{index:07d}")
        # 三份甲件：三次测量时刻
        for step, measured_hour in enumerate((0, 2, 4)):
            ledger.ingest(
                RelationReport(
                    doc_id=f"{relation_id}-O{step}",
                    relation_id=relation_id,
                    measured_at=clock[measured_hour],
                    issued_at=clock[measured_hour + 1],
                    source=telemetry,
                )
            )
        # 两份乙件：基础授权 + 同组续期授权
        ledger.ingest(
            GroupWarrant(
                doc_id=f"{relation_id}-W0",
                relation_id=relation_id,
                group_name=group_a,
                valid_from=clock[0],
                valid_to=clock[3],
                issued_at=clock[1],
                source=source,
            )
        )
        ledger.ingest(
            GroupWarrant(
                doc_id=f"{relation_id}-W1",
                relation_id=relation_id,
                group_name=group_b,
                valid_from=clock[3],
                valid_to=clock[6],
                issued_at=clock[2],
                source=source,
            )
        )
    return ledger


def test_incremental_republish_budget() -> None:
    ledger = _build_million_record_ledger(TOTAL_DOCS)
    publisher = Publisher(ledger)

    start = time.perf_counter()
    version_one = publisher.publish(T0 + 6 * H)
    full_seconds = time.perf_counter() - start
    assert len(version_one.relations) == RELATION_COUNT

    changed_relation = "R-0000042"
    ledger.ingest(
        GroupWarrant(
            doc_id=f"{changed_relation}-C",
            relation_id=changed_relation,
            group_name="丙组",
            valid_from=T0,
            valid_to=T0 + 2 * H,
            issued_at=T0 + 7 * H,
            source="registry",
            corrects_doc_id=f"{changed_relation}-W0",
        )
    )

    tracemalloc.start()
    start = time.perf_counter()
    version_two = publisher.publish(T0 + 8 * H)
    incremental_seconds = time.perf_counter() - start
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert version_two.changed_relations == frozenset({changed_relation})
    assert incremental_seconds <= full_seconds / 4
    assert peak_bytes <= PEAK_LIMIT_BYTES

    # 两个版本并存：旧版保留原归属，新版只在改签窗口内变化
    old_status, old_group, _ = version_one.group_at(changed_relation, T0)
    new_status, new_group, new_docs = version_two.group_at(
        changed_relation, T0
    )
    assert old_status is SegmentStatus.ATTRIBUTED and old_group == "甲组"
    assert new_status is SegmentStatus.ATTRIBUTED and new_group == "丙组"
    assert new_docs == (f"{changed_relation}-C",)

    untouched = "R-0000099"
    assert version_one.view(untouched) == version_two.view(untouched)
    assert version_two.group_at(untouched, T0)[1] == "甲组"
