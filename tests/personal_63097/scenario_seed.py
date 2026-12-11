"""Deterministic seed data for the PERSONAL-63097 scenario."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .quality_ledger import (
    K1_CODE,
    K1_ORIGINAL_EFFECTIVE,
    K2_CODE,
    K2_EFFECTIVE,
    R1_REPORT_DATE,
    RECEIPT_CODE,
)
from .scenario_models import (
    AuditAccount,
    FinishedProduct,
    IndependentReceipt,
    InspectionOrder,
    RelationEdge,
    ReportVersion,
    SampleItem,
)

D_CODE = "D"
TEAM_A = "team-a"
TEAM_B = "team-b"
AUDIT_ACCOUNT_CODE = "AUDIT-1"
FINISHED_PRODUCT_CODE = "FP-1"

PAGE_SAMPLE_CODES = ("D", "Q-S2", "Q-S3", "Z-ARCHIVE")

K1_EDGE_WINDOW_START = date(2026, 1, 1)
K1_EDGE_WINDOW_END = date(2027, 1, 1)
EXPIRED_EDGE_FROM = date(2025, 1, 1)
EXPIRED_EDGE_TO = date(2026, 1, 15)
CORRECTION_EXPIRED_TO = date(2026, 1, 20)


@dataclass
class QualityWorld:
    receipt: IndependentReceipt
    k1: InspectionOrder
    k2: InspectionOrder
    sample_d: SampleItem
    page_samples: dict[str, SampleItem]
    edges: dict[str, RelationEdge]
    audit_account: AuditAccount
    finished_product: FinishedProduct
    r1: ReportVersion


async def seed_quality_world(*, r1_page_size: int = 1) -> QualityWorld:
    receipt = await IndependentReceipt.create(code=RECEIPT_CODE)
    k1 = await InspectionOrder.create(code=K1_CODE, effective_on=K1_ORIGINAL_EFFECTIVE)
    k2 = await InspectionOrder.create(code=K2_CODE, effective_on=K2_EFFECTIVE)

    page_samples: dict[str, SampleItem] = {}
    for code in PAGE_SAMPLE_CODES:
        page_samples[code] = await SampleItem.create(code=code, title=f"样件-{code}")
    sample_d = page_samples[D_CODE]

    edges: dict[str, RelationEdge] = {}
    edges["business_tag"] = await RelationEdge.create(
        sample=sample_d,
        kind="business",
        status="formal",
        weight=1,
        order=k1,
    )
    edges["display_temp"] = await RelationEdge.create(
        sample=sample_d,
        kind="display",
        status="pending_verification",
        weight=1,
    )
    edges["historical_edge"] = await RelationEdge.create(
        sample=sample_d,
        kind="historical",
        status="disabled",
        weight=1,
        order=k1,
    )
    edges["expired_edge"] = await RelationEdge.create(
        sample=sample_d,
        kind="audit",
        status="expired",
        weight=1,
        order=k1,
        valid_from=EXPIRED_EDGE_FROM,
        valid_to=EXPIRED_EDGE_TO,
    )
    edges["rolled_back_audit"] = await RelationEdge.create(
        sample=sample_d,
        kind="temporary_audit",
        status="rolled_back",
        weight=1,
        order=k2,
    )
    edges["audit_k1"] = await RelationEdge.create(
        sample=sample_d,
        kind="audit",
        status="valid",
        weight=1,
        order=k1,
        receipt=receipt,
        valid_from=K1_EDGE_WINDOW_START,
        valid_to=K1_EDGE_WINDOW_END,
    )
    edges["audit_k2"] = await RelationEdge.create(
        sample=sample_d,
        kind="audit",
        status="valid",
        weight=1,
        order=k2,
        receipt=receipt,
        valid_from=K1_EDGE_WINDOW_START,
        valid_to=K1_EDGE_WINDOW_END,
    )
    edges["expired_correction"] = await RelationEdge.create(
        sample=sample_d,
        kind="correction",
        status="known_not_adopted",
        weight=1,
        valid_to=CORRECTION_EXPIRED_TO,
    )
    edges["extension_receipt"] = await RelationEdge.create(
        sample=sample_d,
        kind="extension",
        status="unconfirmed",
        weight=1,
    )

    for code in ("Q-S2", "Q-S3"):
        sample = page_samples[code]
        await RelationEdge.create(
            sample=sample, kind="business", status="formal", weight=1, order=k1
        )

    audit_account = await AuditAccount.create(code=AUDIT_ACCOUNT_CODE, state="closed")
    finished_product = await FinishedProduct.create(
        code=FINISHED_PRODUCT_CODE,
        state="closed",
        sample=sample_d,
        audit_account=audit_account,
    )

    r1 = await ReportVersion.create(
        code="R1", report_date=R1_REPORT_DATE, page_size=r1_page_size, issued=False
    )

    return QualityWorld(
        receipt=receipt,
        k1=k1,
        k2=k2,
        sample_d=sample_d,
        page_samples=page_samples,
        edges=edges,
        audit_account=audit_account,
        finished_product=finished_product,
        r1=r1,
    )
