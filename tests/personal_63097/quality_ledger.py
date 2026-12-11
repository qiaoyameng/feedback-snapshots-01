"""Read model for the quality-ledger regression scenario.

The service deliberately keeps two reads separate, matching the scenario:

* :func:`confirmed_receipt_count` computes the ledger cell. The confirmed unit
  is an independent receipt, so two valid audits on the same receipt count as
  one item (``COUNT(DISTINCT receipt)`` with an eligibility filter).
* :func:`read_version_cell` resolves the lineage a report version traces to.
  An issued version reads the frozen ``LedgerSource`` rows captured at issuance
  (the old edition keeps tracing ``K1`` even after the ``K1`` effective date is
  rescheduled); a current draft recomputes from live effective dates and traces
  the new order (``K2``).

The detail reader (:func:`sample_detail`) returns *every* edge attached to a
sample, including display-only and pending edges, while the ledger source
projection only contains formal, currently-qualified items.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from tortoise.expressions import Q
from tortoise.functions import Count
from tortoise.query_utils import Prefetch

from .scenario_models import (
    AuditAccount,
    FinishedProduct,
    LedgerEntry,
    LedgerSource,
    RelationEdge,
    ReportPageDelivery,
    ReportVersion,
    SampleItem,
)

D_SAMPLE_CODE = "D"

FORMAL_KINDS: tuple[str, ...] = ("business", "audit")
FORMAL_STATUSES: tuple[str, ...] = ("formal", "valid")

K1_CODE = "K1"
K2_CODE = "K2"
RECEIPT_CODE = "R1"

R1_REPORT_DATE = date(2026, 2, 1)
K1_ORIGINAL_EFFECTIVE = date(2026, 1, 1)
K2_EFFECTIVE = date(2026, 3, 1)
K1_RESCHEDULED_EFFECTIVE = date(2026, 12, 20)
CURRENT_CUTOFF = date(2026, 12, 12)


def _window_q(as_of: date, *, prefix: str = "") -> Q:
    """Effective-window predicate: open-ended intervals cover ``as_of``."""
    valid_from = f"{prefix}valid_from" if prefix else "valid_from"
    valid_to = f"{prefix}valid_to" if prefix else "valid_to"
    return (Q(**{f"{valid_from}__isnull": True}) | Q(**{f"{valid_from}__lte": as_of})) & (
        Q(**{f"{valid_to}__isnull": True}) | Q(**{f"{valid_to}__gt": as_of})
    )


def count_eligibility_q(as_of: date) -> Q:
    """Eligibility for the ledger aggregate, resolved from the SampleItem root."""
    return (
        Q(edges__kind__in=list(FORMAL_KINDS))
        & Q(edges__status__in=list(FORMAL_STATUSES))
        & _window_q(as_of, prefix="edges__")
    )


async def confirmed_receipt_count(sample_code: str, as_of: date) -> int:
    """Number of distinct independent receipts behind eligible formal edges."""
    row = (
        await SampleItem.filter(code=sample_code)
        .annotate(
            confirmed_count=Count(
                "edges__receipt",
                distinct=True,
                _filter=count_eligibility_q(as_of),
            )
        )
        .first()
    )
    return int(row.confirmed_count if row is not None else 0)


async def raw_relation_count(sample_code: str) -> int:
    """Unfiltered distinct receipt count used to prove dedup matters."""
    row = (
        await SampleItem.filter(code=sample_code)
        .annotate(raw_count=Count("edges__receipt", distinct=True))
        .first()
    )
    return int(row.raw_count if row is not None else 0)


async def formal_trace_edges(
    sample_code: str,
    as_of: date,
    *,
    require_effective_order: bool = True,
) -> list[RelationEdge]:
    """Formal source associations qualifying at ``as_of``.

    When ``require_effective_order`` is set, the linked inspection order must
    already be effective on/before the read date. This is the caliber that
    moves the current edition from ``K1`` to ``K2`` after the reschedule.
    """
    query = RelationEdge.filter(
        sample_id=sample_code,
        kind__in=list(FORMAL_KINDS),
        status__in=list(FORMAL_STATUSES),
    ).filter(_window_q(as_of))
    if require_effective_order:
        query = query.filter(order__effective_on__lte=as_of)
    return await query.select_related("order", "receipt").order_by("id")


@dataclass
class SourceView:
    order_code: str | None
    receipt_code: str | None
    edge_id: int | None
    kind: str | None = None
    status: str | None = None


@dataclass
class CellView:
    version_code: str
    sample_code: str
    confirmed_count: int
    issued: bool
    sources: list[SourceView] = field(default_factory=list)

    @property
    def trace_order_codes(self) -> list[str]:
        return [source.order_code for source in self.sources if source.order_code]


async def issue_version(version_code: str, sample_code: str = D_SAMPLE_CODE) -> ReportVersion:
    """Compute and freeze a report edition's cell and lineage."""
    version = await ReportVersion.get(code=version_code)
    if version.issued:
        raise RuntimeError(f"report version {version_code} is already issued")

    as_of = version.report_date
    confirmed = await confirmed_receipt_count(sample_code, as_of)
    trace_edges = await formal_trace_edges(sample_code, as_of)

    entry = await LedgerEntry.create(
        version=version,
        sample_id=sample_code,
        confirmed_count=confirmed,
    )
    for edge in trace_edges:
        await LedgerSource.create(
            entry=entry,
            edge=edge,
            order_code=(edge.order.code if edge.order is not None else None),
            receipt_code=(edge.receipt.code if edge.receipt is not None else None),
        )

    version.issued = True
    await version.save()
    return version


async def read_version_cell(version_code: str, sample_code: str = D_SAMPLE_CODE) -> CellView:
    """Read a version cell: frozen lineage for issued editions, live otherwise."""
    version = await ReportVersion.get(code=version_code)

    if version.issued:
        entry = await LedgerEntry.filter(version=version, sample_id=sample_code).first()
        if entry is None:
            raise RuntimeError(f"issued version {version_code} has no ledger entry")
        frozen_sources = await LedgerSource.filter(entry=entry).order_by("id")
        sources = [
            SourceView(
                order_code=source.order_code,
                receipt_code=source.receipt_code,
                edge_id=source.edge_id,
            )
            for source in frozen_sources
        ]
        return CellView(
            version_code=version.code,
            sample_code=sample_code,
            confirmed_count=entry.confirmed_count,
            issued=True,
            sources=sources,
        )

    confirmed = await confirmed_receipt_count(sample_code, version.report_date)
    trace_edges = await formal_trace_edges(sample_code, version.report_date)
    sources = [
        SourceView(
            order_code=edge.order.code if edge.order is not None else None,
            receipt_code=edge.receipt.code if edge.receipt is not None else None,
            edge_id=edge.id,
            kind=edge.kind,
            status=edge.status,
        )
        for edge in trace_edges
    ]
    return CellView(
        version_code=version.code,
        sample_code=sample_code,
        confirmed_count=confirmed,
        issued=False,
        sources=sources,
    )


async def sample_detail(sample_code: str) -> SampleItem | None:
    """Detail read: every edge/association stays visible, display edges included."""
    return (
        await SampleItem.filter(code=sample_code)
        .prefetch_related(
            Prefetch(
                "edges",
                queryset=(RelationEdge.all().select_related("order", "receipt").order_by("id")),
            )
        )
        .first()
    )


async def report_page(version_code: str, page_no: int) -> tuple[ReportVersion, list[SampleItem]]:
    """One stable, ordered report page with only that page's actual associations."""
    version = await ReportVersion.get(code=version_code)
    offset = (page_no - 1) * version.page_size
    page = await (
        SampleItem.all()
        .order_by("code")
        .offset(offset)
        .limit(version.page_size)
        .prefetch_related(
            Prefetch(
                "edges",
                queryset=(RelationEdge.all().select_related("order", "receipt").order_by("id")),
            )
        )
    )
    return version, page


async def record_delivery(version_code: str, page_no: int, team: str) -> ReportPageDelivery:
    version = await ReportVersion.get(code=version_code)
    delivery, _ = await ReportPageDelivery.get_or_create(
        version=version, page_no=page_no, team=team
    )
    return delivery


async def reopen_audit_account(code: str) -> AuditAccount:
    """Reopen the audit account and every finished product booked against it."""
    account = await AuditAccount.get(code=code)
    account.state = "reopened"
    await account.save()
    await FinishedProduct.filter(audit_account=account).update(state="reopened")
    return account
