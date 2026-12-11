"""Domain models for the GSB1109-PERSONAL-63097 quality-ledger regression.

The story is a quality general ledger whose cell reads "confirmed: 1 item".
The models below keep the full shape of that scenario:

* ``SampleItem`` is the sample (``D``) the ledger cell is computed for.
* ``InspectionOrder`` are the inspection orders ``K1`` / ``K2`` whose effective
  dates can be rescheduled after a report version has been issued.
* ``IndependentReceipt`` is the independent receipt shared by two valid audits.
* ``RelationEdge`` is every relationship attached to a sample: formal business
  labels/audits, display-only temporary labels, deactivated historical edges,
  expired edges, rolled-back temporary audits, an expired correction and a
  disposition extension receipt.
* ``ReportVersion`` / ``LedgerEntry`` / ``LedgerSource`` model report versions
  and the frozen lineage of an issued ledger cell.
* ``AuditAccount`` / ``FinishedProduct`` model the reopenable audit account and
  the reopened finished product that retains each record's status.
"""

from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class IndependentReceipt(Model):
    code = fields.CharField(max_length=32, unique=True)

    class Meta:
        table = "ql_receipt"


class InspectionOrder(Model):
    code = fields.CharField(max_length=32, unique=True)
    effective_on = fields.DateField(null=True)

    class Meta:
        table = "ql_inspection_order"


class SampleItem(Model):
    code = fields.CharField(max_length=16, primary_key=True)
    title = fields.CharField(max_length=64, default="")

    class Meta:
        table = "ql_sample"


class RelationEdge(Model):
    kind = fields.CharField(max_length=32)
    status = fields.CharField(max_length=32, default="formal")
    weight = fields.IntField(default=1)
    valid_from = fields.DateField(null=True)
    valid_to = fields.DateField(null=True)

    sample = fields.ForeignKeyField("quality.SampleItem", related_name="edges")
    order = fields.ForeignKeyField("quality.InspectionOrder", related_name="edges", null=True)
    receipt = fields.ForeignKeyField("quality.IndependentReceipt", related_name="edges", null=True)

    class Meta:
        table = "ql_relation_edge"


class ReportVersion(Model):
    code = fields.CharField(max_length=16, unique=True)
    report_date = fields.DateField()
    page_size = fields.IntField(default=2)
    issued = fields.BooleanField(default=False)

    class Meta:
        table = "ql_report_version"


class LedgerEntry(Model):
    version = fields.ForeignKeyField("quality.ReportVersion", related_name="entries")
    sample = fields.ForeignKeyField("quality.SampleItem", related_name="ledger_entries")
    confirmed_count = fields.IntField(default=0)

    class Meta:
        table = "ql_ledger_entry"
        unique_together = (("version", "sample"),)


class LedgerSource(Model):
    entry = fields.ForeignKeyField("quality.LedgerEntry", related_name="sources")
    edge = fields.ForeignKeyField("quality.RelationEdge", related_name="lineage", null=True)
    order_code = fields.CharField(max_length=32)
    receipt_code = fields.CharField(max_length=32, null=True)

    class Meta:
        table = "ql_ledger_source"


class ReportPageDelivery(Model):
    version = fields.ForeignKeyField("quality.ReportVersion", related_name="deliveries")
    page_no = fields.IntField()
    team = fields.CharField(max_length=32)

    class Meta:
        table = "ql_page_delivery"
        unique_together = (("version", "page_no", "team"),)


class AuditAccount(Model):
    code = fields.CharField(max_length=32, unique=True)
    state = fields.CharField(max_length=16, default="open")

    class Meta:
        table = "ql_audit_account"


class FinishedProduct(Model):
    code = fields.CharField(max_length=32, unique=True)
    state = fields.CharField(max_length=16, default="closed")
    sample = fields.ForeignKeyField("quality.SampleItem", related_name="finished_products")
    audit_account = fields.ForeignKeyField("quality.AuditAccount", related_name="products")

    class Meta:
        table = "ql_finished_product"
