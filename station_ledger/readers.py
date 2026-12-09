"""Two generations of report readers that must agree on settled facts.

``LegacyReader`` mimics the retired reporting code: it groups a report's
facts by the station *name* recorded on each fact.  ``HistoricalReader``
groups them by the resolved historical station, falling back to a name
bucket only for facts the ledger has not settled.

Both readers accept the same :class:`~station_ledger.tables.delivery_report`,
so a report can be compared before and after the migration.  For every fact
whose station is provable the historical reader must place it in exactly one
station; the legacy reader may not invent a different one.  Crucially, a
fact that is still pending stays visible to both readers as pending, and a
signed report is never silently re-scoped.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlalchemy as sa

from .tables import binding_issue
from .tables import delivery_fact
from .tables import delivery_report
from .tables import station_binding


@dataclass
class ReportView:
    report_id: int
    period: str
    signed: bool
    selection_version: int
    # station bucket key -> quantity.  ``None`` is the pending bucket.
    buckets: dict = field(default_factory=dict)
    pending: int = 0

    def add(self, key, quantity: int) -> None:
        if key is None:
            self.pending += quantity
        else:
            self.buckets[key] = self.buckets.get(key, 0) + quantity


def _report_row(conn, report_id):
    return conn.execute(
        sa.select(delivery_report).where(
            delivery_report.c.id == report_id
        )
    ).mappings().one()


def _facts(conn, report_id):
    return conn.execute(
        sa.select(
            delivery_fact.c.id,
            delivery_fact.c.station_name,
            delivery_fact.c.quantity,
        ).where(delivery_fact.c.report_id == report_id)
    ).mappings().all()


class LegacyReader:
    """Groups by the name stamped on the fact; this is the old behaviour."""

    name = "legacy"

    def view(self, conn, report_id: int) -> ReportView:
        report = _report_row(conn, report_id)
        view = ReportView(
            report_id, report["period"], report["signed"],
            report["selection_version"],
        )
        for fact in _facts(conn, report_id):
            view.add(fact["station_name"], fact["quantity"])
        return view


class HistoricalReader:
    """Groups by durable historical station, honouring signed selections.

    For a signed report the exact station selection that was signed is
    authoritative: it is read back from ``binding_issue`` so that later
    corrections cannot silently re-scope a signed report.  For an unsigned
    report the current bindings are used.
    """

    name = "historical"

    def view(self, conn, report_id: int) -> ReportView:
        report = _report_row(conn, report_id)
        view = ReportView(
            report_id, report["period"], report["signed"],
            report["selection_version"],
        )
        if report["signed"]:
            issued = conn.execute(
                sa.select(
                    binding_issue.c.fact_id, binding_issue.c.station_id
                ).where(binding_issue.c.report_id == report_id)
            ).mappings().all()
            issued_by_fact = {r["fact_id"]: r["station_id"] for r in issued}
            for fact in _facts(conn, report_id):
                if fact["id"] in issued_by_fact:
                    view.add(
                        issued_by_fact[fact["id"]], fact["quantity"]
                    )
                else:
                    view.add(None, fact["quantity"])
            return view

        bindings = conn.execute(
            sa.select(
                station_binding.c.fact_id, station_binding.c.station_id
            ).where(
                station_binding.c.fact_id.in_(
                    sa.select(delivery_fact.c.id).where(
                        delivery_fact.c.report_id == report_id
                    )
                )
            )
        ).mappings().all()
        by_fact = {r["fact_id"]: r["station_id"] for r in bindings}
        for fact in _facts(conn, report_id):
            view.add(by_fact.get(fact["id"]), fact["quantity"])
        return view


READERS = {"legacy": LegacyReader(), "historical": HistoricalReader()}
