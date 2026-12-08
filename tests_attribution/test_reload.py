"""验收：重新加载两种原来件与授权，比较到达先后与重复到达。"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from temporal_attribution import (
    GroupWarrant,
    Publisher,
    RelationReport,
    Warehouse,
    canonical_version,
    reload_warehouse,
)
from temporal_attribution.publisher import same_views

T0 = datetime(2026, 6, 1)
H = timedelta(hours=1)
AUTHORIZED = frozenset({"registry", "ops-desk"})


def _documents() -> list:
    docs: list = []
    for hour in range(48):
        docs.append(
            RelationReport(
                doc_id=f"obs-{hour:02d}",
                relation_id="R-1",
                measured_at=T0 + hour * H,
                issued_at=T0 + hour * H,
                source="telemetry",
            )
        )
    docs.extend(
        [
            GroupWarrant(
                doc_id="W-A",
                relation_id="R-1",
                group_name="甲组",
                valid_from=T0,
                valid_to=T0 + 24 * H,
                issued_at=T0 + H,
                source="registry",
            ),
            GroupWarrant(
                doc_id="W-B",
                relation_id="R-1",
                group_name="乙组",
                valid_from=T0 + 24 * H,
                valid_to=None,
                issued_at=T0 + 25 * H,
                source="registry",
            ),
            GroupWarrant(
                doc_id="W-D",
                relation_id="R-1",
                group_name="丙组",
                valid_from=T0 + 30 * H,
                valid_to=T0 + 32 * H,
                issued_at=T0 + 40 * H,
                source="ops-desk",
                corrects_doc_id="W-B",
            ),
            GroupWarrant(
                doc_id="W-E",
                relation_id="R-1",
                group_name="丁组",
                valid_from=T0 + 31 * H,
                valid_to=T0 + 33 * H,
                issued_at=T0 + 41 * H,
                source="registry",
            ),
        ]
    )
    return docs


def _publish(ledger) -> list:
    publisher = Publisher(ledger)
    publisher.publish(T0 + 50 * H)
    return list(publisher.latest.relations.items())


def test_reload_is_order_independent() -> None:
    docs = _documents()
    base_ledger, base_result = reload_warehouse(
        Warehouse(documents=tuple(docs), authorized_sources=AUTHORIZED)
    )
    base_fingerprint = canonical_version(base_ledger)
    base_view = _publish(base_ledger)

    rng = random.Random(20260601)
    for trial in range(5):
        shuffled = docs.copy()
        rng.shuffle(shuffled)
        ledger, result = reload_warehouse(
            Warehouse(documents=tuple(shuffled), authorized_sources=AUTHORIZED)
        )
        assert canonical_version(ledger) == base_fingerprint
        assert result.accepted_ids == base_result.accepted_ids
        assert _publish(ledger) == base_view
        # 事件流的内容多重集一致，仅序号/先后随到达顺序不同
        assert sorted(e.reason for e in result.events) == sorted(
            e.reason for e in base_result.events
        )


def test_duplicate_arrivals_do_not_change_canonical_state() -> None:
    docs = _documents()
    duplicated = docs + docs[:6] + [docs[10], docs[10]]
    ledger, result = reload_warehouse(
        Warehouse(documents=tuple(duplicated), authorized_sources=AUTHORIZED)
    )
    clean_ledger, clean_result = reload_warehouse(
        Warehouse(documents=tuple(docs), authorized_sources=AUTHORIZED)
    )
    assert canonical_version(ledger) == canonical_version(clean_ledger)
    assert result.accepted_ids == clean_result.accepted_ids
    assert result.rejected_count == clean_result.rejected_count + 8
    assert all(
        event.reason == "duplicate_ignored" for event in result.rejected
    )
    assert _publish(ledger) == _publish(clean_ledger)


def test_authorization_list_gates_warrants_only() -> None:
    docs = _documents()
    docs.append(
        GroupWarrant(
            doc_id="W-ROGUE",
            relation_id="R-1",
            group_name="黑客组",
            valid_from=T0,
            valid_to=T0 + 48 * H,
            issued_at=T0 + 42 * H,
            source="rogue-bureau",
        )
    )
    ledger, result = reload_warehouse(
        Warehouse(documents=tuple(docs), authorized_sources=AUTHORIZED)
    )
    rejected = {event.doc_id: event.reason for event in result.rejected}
    assert rejected["W-ROGUE"] == "unauthorized_source"
    assert not ledger.has_document("W-ROGUE")

    # 未授权件不参与视图，不会把既有归属冲成冲突
    publisher = Publisher(ledger)
    version = publisher.publish(T0 + 50 * H)
    assert all(
        segment.group_name != "黑客组"
        for segment in version.view("R-1")
    )


def test_reloaded_versions_match_and_old_version_remains_reviewable() -> None:
    docs = _documents()
    ledger, _ = reload_warehouse(
        Warehouse(documents=tuple(docs), authorized_sources=AUTHORIZED)
    )
    publisher = Publisher(ledger)
    first = publisher.publish(T0 + 35 * H)

    ledger.ingest(
        GroupWarrant(
            doc_id="W-F",
            relation_id="R-2",
            group_name="戊组",
            valid_from=T0,
            valid_to=T0 + 10 * H,
            issued_at=T0 + 45 * H,
            source="registry",
        )
    )
    ledger.ingest(
        RelationReport(
            doc_id="obs-R2-0",
            relation_id="R-2",
            measured_at=T0,
            issued_at=T0 + H,
            source="telemetry",
        )
    )
    second = publisher.publish(T0 + 46 * H)

    assert second.changed_relations == frozenset({"R-2"})
    assert same_views(first, second) is False
    # R-1 的段对象在两个版本间共享，旧版视图仍可逐段复核
    assert first.view("R-1") == second.view("R-1")
    assert publisher.version(1).group_at("R-1", T0 + 31 * H)[0] is not None
