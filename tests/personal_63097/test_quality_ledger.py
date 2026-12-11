"""Regression suite for GSB1109-PERSONAL-63097.

Each test maps to one acceptance clause of the quality-ledger scenario:

* the terminal-FK aggregate path used by the confirmed-count source query
  (framework alias regression);
* "确认 1 件" stays one with two valid audits on one independent receipt and
  both actual associations remain queryable in the detail view;
* display-only / pending edges stay visible in detail but never qualify as
  ledger sources;
* expired edges and rolled-back temporary audits (even with weight 1) are
  excluded from formal sources;
* an issued old edition freezes its ``K1`` lineage through a later reschedule,
  pagination continuation uses the same caliber, and only the next edition
  traces ``K2``;
* the reopenable audit account preserves the correction/extension statuses
  and the K1-era valid relation of the reopened finished product;
* a 100k-edge archive only delivers the current small page plus the page's
  actual associations, with a verifiable read scale.
"""

from __future__ import annotations

from datetime import date

import pytest

from tortoise.functions import Count

from .quality_ledger import (
    CURRENT_CUTOFF,
    D_SAMPLE_CODE,
    K1_CODE,
    K1_RESCHEDULED_EFFECTIVE,
    K2_CODE,
    R1_REPORT_DATE,
    confirmed_receipt_count,
    issue_version,
    raw_relation_count,
    read_version_cell,
    record_delivery,
    reopen_audit_account,
    report_page,
    sample_detail,
)
from .scenario_models import (
    AuditAccount,
    FinishedProduct,
    InspectionOrder,
    LedgerSource,
    RelationEdge,
    ReportVersion,
    SampleItem,
)
from .scenario_seed import (
    AUDIT_ACCOUNT_CODE,
    TEAM_A,
    TEAM_B,
    seed_quality_world,
)
from .support import QueryCounter

pytestmark = pytest.mark.asyncio


async def _edge_map(sample_code: str = D_SAMPLE_CODE) -> dict[tuple[str, str], RelationEdge]:
    detail = await sample_detail(sample_code)
    assert detail is not None
    return {(edge.kind, edge.status): edge for edge in detail.edges}


async def test_count_through_terminal_fk_relation_uses_aliased_table(qdb) -> None:
    """Counting a relation path that ends at a forward FK must compile.

    Before the query_utils alias fix, ``Count("edges__order")`` resolved the
    counted PK against the unaliased base table while the JOIN used the
    aliased ``ql_inspection_order__order`` table, failing with
    ``no such column: ql_inspection_order.id``.
    """
    world = await seed_quality_world()

    per_edge = await (
        RelationEdge.filter(sample_id=D_SAMPLE_CODE)
        .annotate(order_count=Count("order"))
        .order_by("id")
        .values_list("order_count", flat=True)
    )
    assert per_edge == [1, 0, 1, 1, 1, 1, 1, 0, 0]

    sample_row = await (
        SampleItem.filter(code=D_SAMPLE_CODE).annotate(order_links=Count("edges__order")).first()
    )
    assert sample_row is not None
    assert sample_row.order_links == 6

    assert world.k1.code == K1_CODE
    assert world.k2.code == K2_CODE


async def test_confirmed_cell_is_one_distinct_receipt(qdb) -> None:
    await seed_quality_world()

    count_at_cutoff = await confirmed_receipt_count(D_SAMPLE_CODE, CURRENT_CUTOFF)
    assert count_at_cutoff == 1

    unfiltered_distinct = await raw_relation_count(D_SAMPLE_CODE)
    assert unfiltered_distinct == 1


async def test_two_valid_audits_share_receipt_but_both_associations_are_queryable(qdb) -> None:
    world = await seed_quality_world()

    non_distinct = await (
        SampleItem.filter(code=D_SAMPLE_CODE).annotate(link_count=Count("edges__receipt")).first()
    )
    assert non_distinct is not None
    assert non_distinct.link_count == 2

    assert await confirmed_receipt_count(D_SAMPLE_CODE, CURRENT_CUTOFF) == 1

    detail = await sample_detail(D_SAMPLE_CODE)
    assert detail is not None
    audits = [edge for edge in detail.edges if edge.kind == "audit" and edge.status == "valid"]
    assert len(audits) == 2
    associations = {
        (edge.order.code if edge.order else None, edge.receipt.code if edge.receipt else None)
        for edge in audits
    }
    assert associations == {(K1_CODE, "R1"), (K2_CODE, "R1")}
    audit_ids = {edge.id for edge in audits}
    assert audit_ids == {world.edges["audit_k1"].id, world.edges["audit_k2"].id}


async def test_display_pending_edge_visible_in_detail_but_absent_from_sources(qdb) -> None:
    world = await seed_quality_world()

    detail = await sample_detail(D_SAMPLE_CODE)
    assert detail is not None
    detail_roles = {(edge.kind, edge.status) for edge in detail.edges}
    assert ("display", "pending_verification") in detail_roles
    display_edge = world.edges["display_temp"]
    assert display_edge.weight == 1

    live_cell = await read_version_cell("R1")
    live_source_ids = {source.edge_id for source in live_cell.sources}
    assert display_edge.id not in live_source_ids
    assert live_cell.trace_order_codes == [K1_CODE, K1_CODE]

    await issue_version("R1")
    issued_cell = await read_version_cell("R1")
    issued_source_ids = {source.edge_id for source in issued_cell.sources}
    assert issued_source_ids == {
        world.edges["business_tag"].id,
        world.edges["audit_k1"].id,
    }
    assert display_edge.id not in issued_source_ids


async def test_expired_edge_and_rolled_back_audit_have_no_formal_qualification(qdb) -> None:
    world = await seed_quality_world()

    assert world.edges["expired_edge"].weight == 1
    assert world.edges["rolled_back_audit"].weight == 1

    cell = await read_version_cell("R1")
    source_ids = {source.edge_id for source in cell.sources}
    assert world.edges["expired_edge"].id not in source_ids
    assert world.edges["rolled_back_audit"].id not in source_ids
    assert world.edges["historical_edge"].id not in source_ids
    assert world.edges["display_temp"].id not in source_ids
    assert world.edges["expired_correction"].id not in source_ids
    assert world.edges["extension_receipt"].id not in source_ids

    assert cell.confirmed_count == 1
    assert cell.trace_order_codes == [K1_CODE, K1_CODE]

    qualifying = await confirmed_receipt_count(D_SAMPLE_CODE, R1_REPORT_DATE)
    assert qualifying == 1


async def test_issued_old_edition_pins_k1_across_reschedule_and_pages(qdb) -> None:
    world = await seed_quality_world(r1_page_size=1)

    await issue_version("R1")
    r1_before = await read_version_cell("R1")
    assert r1_before.confirmed_count == 1
    assert r1_before.issued is True
    assert r1_before.trace_order_codes == [K1_CODE, K1_CODE]
    frozen_edge_ids_before = [source.edge_id for source in r1_before.sources]
    assert frozen_edge_ids_before == [
        world.edges["business_tag"].id,
        world.edges["audit_k1"].id,
    ]

    _, page_one = await report_page("R1", 1)
    assert [sample.code for sample in page_one] == [D_SAMPLE_CODE]
    await record_delivery("R1", 1, TEAM_A)

    await InspectionOrder.filter(code=K1_CODE).update(effective_on=K1_RESCHEDULED_EFFECTIVE)

    _, page_two = await report_page("R1", 2)
    assert [sample.code for sample in page_two] == ["Q-S2"]
    await record_delivery("R1", 2, TEAM_B)

    r1_after = await read_version_cell("R1")
    assert r1_after.confirmed_count == 1
    assert [source.edge_id for source in r1_after.sources] == frozen_edge_ids_before
    assert all(source.order_code == K1_CODE for source in r1_after.sources)
    assert r1_after.trace_order_codes == [K1_CODE, K1_CODE]

    _, page_one_reread = await report_page("R1", 1)
    assert [sample.code for sample in page_one_reread] == [D_SAMPLE_CODE]

    frozen_order_codes = await LedgerSource.filter(entry__version__code="R1").values_list(
        "order_code", flat=True
    )
    assert frozen_order_codes == [K1_CODE, K1_CODE]

    r2 = await ReportVersion.create(
        code="R2", report_date=CURRENT_CUTOFF, page_size=1, issued=False
    )
    await issue_version("R2")
    r2_cell = await read_version_cell("R2")
    assert r2_cell.confirmed_count == 1
    assert r2_cell.trace_order_codes == [K2_CODE]
    assert [source.edge_id for source in r2_cell.sources] == [world.edges["audit_k2"].id]
    assert r2_cell.sources[0].receipt_code == "R1"
    assert r2.code == "R2"

    detail = await sample_detail(D_SAMPLE_CODE)
    assert detail is not None
    assert len(detail.edges) == 9
    statuses = {(edge.kind, edge.status) for edge in detail.edges}
    assert ("display", "pending_verification") in statuses
    assert ("audit", "valid") in statuses

    deliveries = await ReportVersion.filter(code="R1").first()
    assert deliveries is not None
    delivery_teams = await deliveries.deliveries.order_by("page_no").values_list("page_no", "team")
    assert delivery_teams == [(1, TEAM_A), (2, TEAM_B)]


async def test_reopen_audit_account_keeps_statuses_and_k1_relation(qdb) -> None:
    world = await seed_quality_world()

    account_before = await AuditAccount.get(code=AUDIT_ACCOUNT_CODE)
    assert account_before.state == "closed"
    product_before = await FinishedProduct.get(code="FP-1")
    assert product_before.state == "closed"

    reopened = await reopen_audit_account(AUDIT_ACCOUNT_CODE)
    assert reopened.state == "reopened"
    account_after = await AuditAccount.get(code=AUDIT_ACCOUNT_CODE)
    assert account_after.state == "reopened"
    product_after = await FinishedProduct.get(code="FP-1")
    assert product_after.state == "reopened"

    edge_map = await _edge_map()
    correction = edge_map[("correction", "known_not_adopted")]
    extension = edge_map[("extension", "unconfirmed")]
    detail = await sample_detail(D_SAMPLE_CODE)
    assert detail is not None
    k1_audit = next(
        edge
        for edge in detail.edges
        if edge.kind == "audit"
        and edge.status == "valid"
        and edge.order is not None
        and edge.order.code == K1_CODE
    )
    assert correction.status == "known_not_adopted"
    assert extension.status == "unconfirmed"
    assert k1_audit.status == "valid"
    assert k1_audit.valid_from is not None and k1_audit.valid_to is not None
    assert k1_audit.valid_from <= R1_REPORT_DATE < k1_audit.valid_to

    await issue_version("R1")
    r1_cell = await read_version_cell("R1")
    assert world.edges["audit_k1"].id in {source.edge_id for source in r1_cell.sources}
    assert all(code == K1_CODE for code in r1_cell.trace_order_codes)


async def test_reader_scale_with_100k_unrelated_edges(qdb) -> None:
    page_samples = []
    for index in range(6):
        sample = await SampleItem.create(code=f"P{index}", title=f"页样-{index}")
        page_samples.append(sample)
        for _ in range(2):
            await RelationEdge.create(sample=sample, kind="business", status="formal", weight=1)

    archive = await SampleItem.create(code="ZZ-ARCHIVE", title="十万无关边档案")
    archive_edges = [
        RelationEdge(sample=archive, kind="inspection_edge", status="valid", weight=1)
        for _ in range(100_000)
    ]
    await RelationEdge.bulk_create(archive_edges, batch_size=2000)

    await ReportVersion.create(code="BIG", report_date=CURRENT_CUTOFF, page_size=2)

    connection = qdb.connections.get("quality")
    counter = QueryCounter(connection)
    try:
        _, page = await report_page("BIG", 1)
        assert [sample.code for sample in page] == ["P0", "P1"]
        assert len(page) == 2
        delivered_edges = [edge for sample in page for edge in sample.edges]
        assert len(delivered_edges) == 4
        assert {edge.sample_id for edge in delivered_edges} == {"P0", "P1"}

        summary = counter.summary()
        assert summary["edge_queries"] == 1
        assert summary["read_queries"] <= 4
        assert summary["rows_fetched"] <= 20
        edge_parameters = counter.edge_id_parameters()
        assert "P0" in edge_parameters and "P1" in edge_parameters
        assert "ZZ-ARCHIVE" not in edge_parameters

        edge_sql = counter.edge_queries()[0]
        assert "sample_id" in edge_sql and "IN" in edge_sql.upper()
    finally:
        counter.restore()

    archive_edge_count = await RelationEdge.filter(sample_id="ZZ-ARCHIVE").count()
    assert archive_edge_count == 100_000
    total_edge_count = await RelationEdge.all().count()
    assert total_edge_count == 100_012


async def test_same_read_window_statuses_are_distinct_and_stable(qdb) -> None:
    await seed_quality_world()

    detail = await sample_detail(D_SAMPLE_CODE)
    assert detail is not None
    status_by_kind: dict[str, str] = {}
    for edge in detail.edges:
        status_by_kind.setdefault(edge.kind, edge.status)

    assert status_by_kind["correction"] == "known_not_adopted"
    assert status_by_kind["extension"] == "unconfirmed"
    assert status_by_kind["display"] == "pending_verification"
    assert status_by_kind["historical"] == "disabled"

    await reopen_audit_account(AUDIT_ACCOUNT_CODE)

    detail_after = await sample_detail(D_SAMPLE_CODE)
    assert detail_after is not None
    statuses_after = {edge.kind: edge.status for edge in detail_after.edges}
    assert statuses_after["correction"] == "known_not_adopted"
    assert statuses_after["extension"] == "unconfirmed"
    assert date(2026, 12, 12) == CURRENT_CUTOFF
