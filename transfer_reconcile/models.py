"""Tortoise models for the transfer-order reconciliation ledger.

The design is event sourced:

* Every inbound document is normalised into an immutable ``LedgerEvent`` row,
  deduplicated by ``event_uid`` so that receipt retransmissions only land once.
* ``TransferRecord`` is the *current account* projected from the event stream.
  It never trusts an incoming document blindly; it is rebuilt by replaying the
  events in business order (``seq``, with arrival order as the tie breaker)
  every time the projection is refreshed.

Because every projection is a pure function of the full, ordered event
history, a late document automatically settles at its true business position,
and point-in-time reports before/after any receipt are stable no matter when
the bytes actually arrive.
"""

from tortoise import fields
from tortoise.indexes import Index
from tortoise.models import Model


class LedgerEvent(Model):
    """One immutable inbound document (snapshot or per-order revision)."""

    id = fields.IntField(primary_key=True)
    event_uid = fields.CharField(max_length=128, unique=True)
    order_code = fields.CharField(max_length=64, null=True, index=True)
    doc_type = fields.CharField(max_length=32)
    region = fields.CharField(max_length=32, null=True)
    seq = fields.IntField()
    arrival_seq = fields.IntField()
    received_at = fields.DatetimeField(auto_now_add=True)
    doc_time = fields.DatetimeField(null=True)
    status = fields.CharField(max_length=64, null=True)
    status_provided = fields.BooleanField(default=False)
    destination = fields.CharField(max_length=64, null=True)
    destination_provided = fields.BooleanField(default=False)
    clear_destination = fields.BooleanField(default=False)
    can_clear_destination = fields.BooleanField(default=False)
    payload = fields.JSONField(default=dict)

    class Meta:
        table = "ledger_event"
        indexes = [Index(fields=["order_code", "seq"])]


class TransferRecord(Model):
    """Current account of one transfer order, projected from ``LedgerEvent``."""

    id = fields.IntField(primary_key=True)
    order_code = fields.CharField(max_length=64, unique=True)
    is_active = fields.BooleanField(default=True)
    current_region = fields.CharField(max_length=32, null=True)
    status = fields.CharField(max_length=64, null=True)
    destination_warehouse = fields.CharField(max_length=64, null=True)
    pending_destination_review = fields.BooleanField(default=False)
    counted_in_inventory = fields.BooleanField(default=False)
    inventory_region = fields.CharField(max_length=32, null=True)
    covered_by_snapshot = fields.BooleanField(default=False)
    last_event_uid = fields.CharField(max_length=128, null=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "transfer_record"


class InboundReceipt(Model):
    """Append-only audit trail of each ingestion attempt (replays included)."""

    id = fields.IntField(primary_key=True)
    event_uid = fields.CharField(max_length=128, index=True)
    accepted = fields.BooleanField()
    duplicate = fields.BooleanField(default=False)
    reason = fields.CharField(max_length=255, null=True)
    received_at = fields.DatetimeField(auto_now_add=True)
    payload = fields.JSONField(default=dict)

    class Meta:
        table = "inbound_receipt"


class ReportArchive(Model):
    """Frozen point-in-time report; later events can never mutate it."""

    id = fields.IntField(primary_key=True)
    report_uid = fields.CharField(max_length=128, unique=True)
    name = fields.CharField(max_length=128)
    cutoff_event_id = fields.IntField()
    created_at = fields.DatetimeField(auto_now_add=True)
    content = fields.JSONField(default=dict)

    class Meta:
        table = "report_archive"


ALL_MODELS = [LedgerEvent, TransferRecord, InboundReceipt, ReportArchive]
