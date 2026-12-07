"""Sealed-evidence order batch reconciliation built on Peewee.

Domain mapping (题面概念 -> 本模块对象)::

    渠道 (channel)                 -> Channel / channel_code ("A"=渠道甲, "B"=渠道乙)
    日批 / 批号 (daily batch)      -> DailyBatch + BatchScopeLine + ChannelBatchState
    应收行号清单 (line list)        -> ManifestItem (line_type="receivable"|"cancellation")
    取消行号 / 取消证据             -> ManifestItem(line_type="cancellation") + CancellationReceipt (回单)
    暂存表批插 (staging batch load) -> StagingLine, selected with Peewee queries and
                                      batch-inserted into AccountLine via insert_many
    人工补录 / 普通单条入口         -> ManualEntry via OrderSealLedger.create_single_entry
    封存件 (sealed evidence)       -> EvidenceSeal (immutable payload + sha256)
    差异证据 (conflict evidence)   -> DiscrepancyRecord (field diffs, both seal refs)
    追到账 (trace to ledger)       -> AccountLine + AccountVersion + trace_line()
    可见批号推进 (release gate)    -> BatchRelease + ChannelBatchState.visible_batch_no
    互换 / 重放一致性               -> OrderSealLedger.result_snapshot() canonical state

The reconciler is a convergent projection: every intake is sealed first, then
``reconcile`` recomputes the authoritative ledger state from all sealed
evidence for one channel-day using Peewee queries.  Arrival order therefore
does not change the final release scope, confirmed manual entries or the
effective account versions; replaying the same lists is idempotent.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from peewee import (
    AutoField,
    BooleanField,
    CharField,
    DatabaseProxy,
    IntegerField,
    Model,
    SqliteDatabase,
    TextField,
)

LINE_RECEIVABLE = "receivable"
LINE_CANCELLATION = "cancellation"

DECISION_POSTED_BATCH = "posted_batch"
DECISION_POSTED_MANUAL = "posted_manual"
DECISION_CANCELED = "canceled"
DECISION_AWAITING = "awaiting_evidence"
DECISION_LISTED_ONLY = "listed_only"

STATUS_POSTED = "posted"
STATUS_CANCELED = "canceled"

SOURCE_BATCH = "batch"
SOURCE_MANUAL = "manual"
SOURCE_EVIDENCE = "evidence"

SEAL_KIND_BATCH = "batch_wave"
SEAL_KIND_MANIFEST = "manifest"
SEAL_KIND_GOODS = "goods_receipt"
SEAL_KIND_CANCELLATION = "cancellation_receipt"
SEAL_KIND_MANUAL = "manual_entry"

_MISSING = object()


def canonical_json(value: Any) -> str:
    """Stable JSON text used for hashing, diffs and snapshots."""
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_json_default,
    )


def _json_default(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def account_key(channel_code: str, batch_date: str, line_no: int) -> str:
    return f"account:{channel_code}:{batch_date}:{line_no}"


def state_key(channel_code: str, batch_date: str) -> str:
    return f"state:{channel_code}:{batch_date}"


def batch_key(channel_code: str, batch_date: str, batch_no: int) -> str:
    return f"batch:{channel_code}:{batch_date}:{batch_no}"


def scope_key(channel_code: str, batch_date: str, batch_no: int, line_no: int) -> str:
    return f"scope:{channel_code}:{batch_date}:{batch_no}:{line_no}"


def release_key(channel_code: str, batch_date: str, batch_no: int) -> str:
    return f"release:{channel_code}:{batch_date}:{batch_no}"


def disposition_key(channel_code: str, batch_date: str, line_no: int) -> str:
    return f"disposition:{channel_code}:{batch_date}:{line_no}"


def staging_key(channel_code: str, batch_date: str, line_no: int) -> str:
    return f"staging:{channel_code}:{batch_date}:{line_no}"


def manifest_key(channel_code: str, batch_date: str, line_no: int) -> str:
    return f"manifest:{channel_code}:{batch_date}:{line_no}"


def field_diffs(manual_payload: dict[str, Any], batch_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return field-level differences between a manual fact and batch input."""
    diffs: list[dict[str, Any]] = []
    for field in sorted(set(manual_payload) | set(batch_payload)):
        manual_value = manual_payload.get(field, _MISSING)
        batch_value = batch_payload.get(field, _MISSING)
        if canonical_json(manual_value) != canonical_json(batch_value):
            diffs.append(
                {
                    "field": field,
                    "manual": None if manual_value is _MISSING else manual_value,
                    "batch": None if batch_value is _MISSING else batch_value,
                }
            )
    return diffs


db_proxy = DatabaseProxy()


class _SealModel(Model):
    class Meta:
        database = db_proxy


class Channel(_SealModel):
    channel_code = CharField(primary_key=True, max_length=64)
    channel_name = CharField(max_length=128)

    class Meta:
        table_name = "oseal_channel"


class ChannelBatchState(_SealModel):
    state_key = CharField(primary_key=True, max_length=160)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    visible_batch_no = IntegerField(default=1)

    class Meta:
        table_name = "oseal_channel_batch_state"


class DailyBatch(_SealModel):
    batch_key = CharField(primary_key=True, max_length=200)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    batch_no = IntegerField()
    scope_json = TextField(default="[]")

    class Meta:
        table_name = "oseal_daily_batch"


class BatchScopeLine(_SealModel):
    scope_key = CharField(primary_key=True, max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    batch_no = IntegerField()
    line_no = IntegerField()

    class Meta:
        table_name = "oseal_batch_scope_line"
        indexes = ((("channel_code", "batch_date", "batch_no", "line_no"), True),)


class EvidenceSeal(_SealModel):
    seal_key = CharField(primary_key=True, max_length=220)
    kind = CharField(max_length=40, index=True)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField(null=True)
    payload_json = TextField()
    content_sha256 = CharField(max_length=64)
    event_seq = IntegerField(default=0)

    class Meta:
        table_name = "oseal_evidence_seal"


class StagingLine(_SealModel):
    staging_key = CharField(primary_key=True, max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    order_no = CharField(max_length=128, null=True)
    version = IntegerField(default=1)
    payload_json = TextField()
    seal_key = CharField(max_length=220)
    wave_key = CharField(max_length=128, null=True)

    class Meta:
        table_name = "oseal_staging_line"
        indexes = ((("channel_code", "batch_date", "line_no"), True),)


class ManifestItem(_SealModel):
    manifest_key = CharField(primary_key=True, max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    line_type = CharField(max_length=40, default=LINE_RECEIVABLE)
    seal_key = CharField(max_length=220)

    class Meta:
        table_name = "oseal_manifest_item"
        indexes = ((("channel_code", "batch_date", "line_no"), True),)


class GoodsReceipt(_SealModel):
    receipt_key = CharField(primary_key=True, max_length=220)
    seal_key = CharField(max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    payload_json = TextField()

    class Meta:
        table_name = "oseal_goods_receipt"
        indexes = ((("channel_code", "batch_date", "line_no"), False),)


class CancellationReceipt(_SealModel):
    receipt_key = CharField(primary_key=True, max_length=220)
    seal_key = CharField(max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    payload_json = TextField()

    class Meta:
        table_name = "oseal_cancellation_receipt"
        indexes = ((("channel_code", "batch_date", "line_no"), False),)


class ManualEntry(_SealModel):
    entry_ref = CharField(primary_key=True, max_length=220)
    seal_key = CharField(max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField(null=True)
    order_no = CharField(max_length=128)
    payload_json = TextField()
    confirmed = BooleanField(default=False)
    operator = CharField(max_length=128, null=True)
    created_seq = IntegerField(default=0)
    version = IntegerField(default=1)

    class Meta:
        table_name = "oseal_manual_entry"
        indexes = ((("channel_code", "batch_date", "order_no"), False),)


class AccountLine(_SealModel):
    account_key = CharField(primary_key=True, max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    order_no = CharField(max_length=128, null=True)
    source = CharField(max_length=40)
    status = CharField(max_length=40)
    current_version = IntegerField(default=1)
    payload_json = TextField(default="{}")
    evidence_keys_json = TextField(default="[]")
    frozen_release_key = CharField(max_length=220, null=True)
    updated_seq = IntegerField(default=0)

    class Meta:
        table_name = "oseal_account_line"
        indexes = ((("channel_code", "batch_date", "line_no"), True),)


class AccountVersion(_SealModel):
    id = AutoField()
    account_key = CharField(max_length=220, index=True)
    version = IntegerField()
    status = CharField(max_length=40)
    source = CharField(max_length=40)
    payload_json = TextField()
    reason = CharField(max_length=128)
    evidence_keys_json = TextField(default="[]")

    class Meta:
        table_name = "oseal_account_version"
        indexes = ((("account_key", "version"), True),)


class LineDisposition(_SealModel):
    disposition_key = CharField(primary_key=True, max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    decision = CharField(max_length=40)
    reason = CharField(max_length=128, null=True)
    evidence_keys_json = TextField(default="[]")
    updated_seq = IntegerField(default=0)

    class Meta:
        table_name = "oseal_line_disposition"


class DiscrepancyRecord(_SealModel):
    discrepancy_key = CharField(primary_key=True, max_length=260)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    order_no = CharField(max_length=128, null=True)
    manual_entry_ref = CharField(max_length=220)
    manual_seal_key = CharField(max_length=220)
    staging_seal_key = CharField(max_length=220)
    field_diffs_json = TextField()
    status = CharField(max_length=40, default="preserved")

    class Meta:
        table_name = "oseal_discrepancy_record"


class BatchRelease(_SealModel):
    release_key = CharField(primary_key=True, max_length=220)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    batch_no = IntegerField()
    scope_json = TextField()
    created_seq = IntegerField(default=0)

    class Meta:
        table_name = "oseal_batch_release"


class LateCorrection(_SealModel):
    correction_key = CharField(primary_key=True, max_length=260)
    channel_code = CharField(max_length=64, index=True)
    batch_date = CharField(max_length=32, index=True)
    line_no = IntegerField()
    release_key = CharField(max_length=220)
    incoming_seal_key = CharField(max_length=220)
    incoming_payload_json = TextField()
    field_diffs_json = TextField()
    status = CharField(max_length=40, default="quarantined_after_seal")

    class Meta:
        table_name = "oseal_late_correction"


MODELS = [
    Channel,
    ChannelBatchState,
    DailyBatch,
    BatchScopeLine,
    EvidenceSeal,
    StagingLine,
    ManifestItem,
    GoodsReceipt,
    CancellationReceipt,
    ManualEntry,
    AccountLine,
    AccountVersion,
    LineDisposition,
    DiscrepancyRecord,
    BatchRelease,
    LateCorrection,
]


class OrderSealLedger:
    """Peewee-backed ledger that reconciles sealed channel evidence to accounts."""

    def __init__(self, database: SqliteDatabase | None = None, *, create_schema: bool = True):
        self.db = database or SqliteDatabase(":memory:")
        db_proxy.initialize(self.db)
        if create_schema:
            self.db.create_tables(MODELS, safe=True)

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------------ setup

    def register_channel(self, channel_code: str, channel_name: str | None = None) -> Channel:
        channel, _ = Channel.get_or_create(
            channel_code=channel_code,
            defaults={"channel_name": channel_name or channel_code},
        )
        if channel_name and channel.channel_name != channel_name:
            channel.channel_name = channel_name
            channel.save()
        return channel

    def open_daily_batch(
        self,
        channel_code: str,
        batch_date: str,
        line_numbers: Iterable[int],
        *,
        batch_no: int = 1,
        channel_name: str | None = None,
    ) -> DailyBatch:
        """Declare the real daily batch scope (the 日批 line range in the local DB)."""
        self.register_channel(channel_code, channel_name)
        line_numbers = list(line_numbers)
        state, _ = ChannelBatchState.get_or_create(
            state_key=state_key(channel_code, batch_date),
            defaults={
                "channel_code": channel_code,
                "batch_date": batch_date,
                "visible_batch_no": batch_no,
            },
        )
        batch, _ = DailyBatch.get_or_create(
            batch_key=batch_key(channel_code, batch_date, batch_no),
            defaults={
                "channel_code": channel_code,
                "batch_date": batch_date,
                "batch_no": batch_no,
                "scope_json": canonical_json(line_numbers),
            },
        )
        for line_no in line_numbers:
            BatchScopeLine.get_or_create(
                scope_key=scope_key(channel_code, batch_date, batch_no, line_no),
                defaults={
                    "channel_code": channel_code,
                    "batch_date": batch_date,
                    "batch_no": batch_no,
                    "line_no": line_no,
                },
            )
        return batch

    def visible_batch_no(self, channel_code: str, batch_date: str) -> int:
        state = ChannelBatchState.get_or_none(
            ChannelBatchState.state_key == state_key(channel_code, batch_date)
        )
        return state.visible_batch_no if state else 1

    # ------------------------------------------------------------- evidence

    def _seal(
        self,
        kind: str,
        channel_code: str,
        batch_date: str,
        payload: Any,
        seal_key: str,
        *,
        line_no: int | None = None,
        event_seq: int = 0,
    ) -> EvidenceSeal:
        payload_text = canonical_json(payload)
        seal, _ = EvidenceSeal.get_or_create(
            seal_key=seal_key,
            defaults={
                "kind": kind,
                "channel_code": channel_code,
                "batch_date": batch_date,
                "line_no": line_no,
                "payload_json": payload_text,
                "content_sha256": sha256_text(payload_text),
                "event_seq": event_seq,
            },
        )
        return seal

    def receive_batch_wave(
        self,
        channel_code: str,
        batch_date: str,
        event_key: str,
        rows: Iterable[dict[str, Any]],
        *,
        event_seq: int = 0,
    ) -> list[StagingLine]:
        """Batch-load a staging wave (暂存表) via Peewee batch insert."""
        rows = list(rows)
        seal_key = f"seal:{event_key}"
        self._seal(
            SEAL_KIND_BATCH,
            channel_code,
            batch_date,
            {"event_key": event_key, "rows": rows},
            seal_key,
            event_seq=event_seq,
        )
        inserted: list[dict[str, Any]] = []
        touched_keys: list[str] = []
        with self.db.atomic():
            for row in rows:
                line_no = int(row["line_no"])
                payload = row.get("payload", {})
                payload_text = canonical_json(payload)
                key = staging_key(channel_code, batch_date, line_no)
                touched_keys.append(key)
                existing = StagingLine.get_or_none(StagingLine.staging_key == key)
                if existing is None:
                    inserted.append(
                        {
                            "staging_key": key,
                            "channel_code": channel_code,
                            "batch_date": batch_date,
                            "line_no": line_no,
                            "order_no": str(row["order_no"]) if row.get("order_no") is not None else None,
                            "version": 1,
                            "payload_json": payload_text,
                            "seal_key": seal_key,
                            "wave_key": event_key,
                        }
                    )
                elif existing.payload_json != payload_text:
                    existing.version += 1
                    existing.payload_json = payload_text
                    existing.seal_key = seal_key
                    existing.wave_key = event_key
                    if row.get("order_no") is not None:
                        existing.order_no = str(row["order_no"])
                    existing.save()
            if inserted:
                StagingLine.insert_many(inserted).execute()
            current = list(
                StagingLine.select()
                .where(StagingLine.staging_key << touched_keys)
                .order_by(StagingLine.line_no)
            )
        return current

    def receive_manifest(
        self,
        channel_code: str,
        batch_date: str,
        event_key: str,
        items: Iterable[dict[str, Any]],
        *,
        event_seq: int = 0,
    ) -> list[ManifestItem]:
        """Receive the daily receivable line-number list (includes cancel lines)."""
        items = list(items)
        seal_key = f"seal:{event_key}"
        self._seal(
            SEAL_KIND_MANIFEST,
            channel_code,
            batch_date,
            {"event_key": event_key, "items": items},
            seal_key,
            event_seq=event_seq,
        )
        result: list[ManifestItem] = []
        with self.db.atomic():
            for item in items:
                line_no = int(item["line_no"])
                line_type = item.get("line_type", LINE_RECEIVABLE)
                key = manifest_key(channel_code, batch_date, line_no)
                record, _ = ManifestItem.get_or_create(
                    manifest_key=key,
                    defaults={
                        "channel_code": channel_code,
                        "batch_date": batch_date,
                        "line_no": line_no,
                        "line_type": line_type,
                        "seal_key": seal_key,
                    },
                )
                record.line_type = line_type
                record.seal_key = seal_key
                record.save()
                result.append(record)
        return sorted(result, key=lambda item: item.line_no)

    def receive_goods_receipt(
        self,
        channel_code: str,
        batch_date: str,
        line_no: int,
        event_key: str,
        payload: dict[str, Any],
        *,
        event_seq: int = 0,
    ) -> GoodsReceipt:
        seal_key = f"seal:{event_key}"
        self._seal(
            SEAL_KIND_GOODS,
            channel_code,
            batch_date,
            payload,
            seal_key,
            line_no=line_no,
            event_seq=event_seq,
        )
        receipt, _ = GoodsReceipt.get_or_create(
            receipt_key=event_key,
            defaults={
                "seal_key": seal_key,
                "channel_code": channel_code,
                "batch_date": batch_date,
                "line_no": line_no,
                "payload_json": canonical_json(payload),
            },
        )
        return receipt

    def receive_cancellation_receipt(
        self,
        channel_code: str,
        batch_date: str,
        line_no: int,
        event_key: str,
        payload: dict[str, Any],
        *,
        event_seq: int = 0,
    ) -> CancellationReceipt:
        """Receive a channel receipt (回单) adjudicating a line cancellation."""
        seal_key = f"seal:{event_key}"
        self._seal(
            SEAL_KIND_CANCELLATION,
            channel_code,
            batch_date,
            payload,
            seal_key,
            line_no=line_no,
            event_seq=event_seq,
        )
        receipt, _ = CancellationReceipt.get_or_create(
            receipt_key=event_key,
            defaults={
                "seal_key": seal_key,
                "channel_code": channel_code,
                "batch_date": batch_date,
                "line_no": line_no,
                "payload_json": canonical_json(payload),
            },
        )
        return receipt

    def create_single_entry(
        self,
        channel_code: str,
        batch_date: str,
        order_no: str,
        payload: dict[str, Any],
        *,
        entry_ref: str,
        line_no: int | None = None,
        confirmed: bool = False,
        operator: str | None = None,
        event_seq: int = 0,
    ) -> ManualEntry:
        """Preserved ordinary single-record entry (普通单条入口) / 人工补录.

        Confirmed entries are human facts: batch reconciliation never overwrites
        them; a colliding batch input is preserved as discrepancy evidence.
        """
        seal_key = f"seal:{entry_ref}"
        self._seal(
            SEAL_KIND_MANUAL,
            channel_code,
            batch_date,
            {"entry_ref": entry_ref, "order_no": order_no, "payload": payload,
             "confirmed": confirmed, "operator": operator},
            seal_key,
            line_no=line_no,
            event_seq=event_seq,
        )
        entry, created = ManualEntry.get_or_create(
            entry_ref=entry_ref,
            defaults={
                "seal_key": seal_key,
                "channel_code": channel_code,
                "batch_date": batch_date,
                "line_no": line_no,
                "order_no": str(order_no),
                "payload_json": canonical_json(payload),
                "confirmed": bool(confirmed),
                "operator": operator,
                "created_seq": event_seq,
                "version": 1,
            },
        )
        if not created:
            entry.payload_json = canonical_json(payload)
            entry.confirmed = bool(confirmed) or entry.confirmed
            if line_no is not None:
                entry.line_no = line_no
            entry.save()
        return entry

    # ------------------------------------------------------------- queries

    def staging_scope_select(self, channel_code: str, batch_date: str) -> Any:
        """Peewee query that selects the real staging processing scope."""
        return (
            StagingLine.select()
            .where(
                (StagingLine.channel_code == channel_code)
                & (StagingLine.batch_date == batch_date)
            )
            .order_by(StagingLine.line_no, StagingLine.version)
        )

    def batch_scope_lines(self, channel_code: str, batch_date: str, batch_no: int | None = None) -> list[int]:
        state = ChannelBatchState.get_or_none(
            ChannelBatchState.state_key == state_key(channel_code, batch_date)
        )
        if batch_no is None:
            batch_no = state.visible_batch_no if state else 1
        rows = (
            BatchScopeLine.select(BatchScopeLine.line_no)
            .where(
                (BatchScopeLine.channel_code == channel_code)
                & (BatchScopeLine.batch_date == batch_date)
                & (BatchScopeLine.batch_no == batch_no)
            )
            .order_by(BatchScopeLine.line_no)
        )
        return [row.line_no for row in rows]

    def completion_status(self, channel_code: str, batch_date: str, batch_no: int | None = None) -> dict[str, Any]:
        """Query-based gate: all receivable and cancellation evidence collected."""
        state = ChannelBatchState.get_or_none(
            ChannelBatchState.state_key == state_key(channel_code, batch_date)
        )
        if batch_no is None:
            batch_no = state.visible_batch_no if state else 1
        batch = DailyBatch.get_or_none(
            DailyBatch.batch_key == batch_key(channel_code, batch_date, batch_no)
        )
        if batch is None:
            return {
                "ready": False,
                "batch_no": batch_no,
                "reason": "no_open_batch",
                "missing_manifest_lines": [],
                "missing_cancellation_evidence": [],
                "missing_decisions": [],
            }
        scope_lines = self.batch_scope_lines(channel_code, batch_date, batch_no)
        manifest = {
            item.line_no: item
            for item in ManifestItem.select().where(
                (ManifestItem.channel_code == channel_code)
                & (ManifestItem.batch_date == batch_date)
            )
        }
        cancel_lines = {
            receipt.line_no
            for receipt in CancellationReceipt.select(
                CancellationReceipt.line_no
            ).where(
                (CancellationReceipt.channel_code == channel_code)
                & (CancellationReceipt.batch_date == batch_date)
            )
        }
        decided_lines = {
            item.line_no
            for item in LineDisposition.select(LineDisposition.line_no).where(
                (LineDisposition.channel_code == channel_code)
                & (LineDisposition.batch_date == batch_date)
            )
        }
        missing_manifest = [line for line in scope_lines if line not in manifest]
        missing_cancel = [
            line
            for line in scope_lines
            if line in manifest
            and manifest[line].line_type == LINE_CANCELLATION
            and line not in cancel_lines
        ]
        missing_decisions = [line for line in scope_lines if line not in decided_lines]
        ready = not (missing_manifest or missing_cancel or missing_decisions)
        return {
            "ready": ready,
            "batch_no": batch_no,
            "reason": None if ready else "evidence_incomplete",
            "scope_lines": scope_lines,
            "missing_manifest_lines": missing_manifest,
            "missing_cancellation_evidence": missing_cancel,
            "missing_decisions": missing_decisions,
        }

    # ---------------------------------------------------------- reconciliation

    def _linked_manual_line(self, entry: ManualEntry, staging_by_line: dict[int, StagingLine], scope_lines: set[int]) -> int | None:
        if entry.line_no is not None:
            return int(entry.line_no)
        for line_no, staging in staging_by_line.items():
            if staging.order_no is not None and staging.order_no == entry.order_no:
                return line_no
        for line_no in scope_lines:
            if str(line_no) == str(entry.order_no):
                return line_no
        return None

    def reconcile(self, channel_code: str, batch_date: str, *, event_seq: int = 0) -> dict[str, Any]:
        """Convergent projection of all sealed evidence into the account ledger."""
        with self.db.atomic():
            scope_rows = list(
                BatchScopeLine.select().where(
                    (BatchScopeLine.channel_code == channel_code)
                    & (BatchScopeLine.batch_date == batch_date)
                )
            )
            scope_lines = {row.line_no for row in scope_rows}
            manifest_by_line = {
                item.line_no: item
                for item in ManifestItem.select().where(
                    (ManifestItem.channel_code == channel_code)
                    & (ManifestItem.batch_date == batch_date)
                )
            }
            staging_by_line = {
                item.line_no: item
                for item in self.staging_scope_select(channel_code, batch_date)
            }
            goods_by_line: dict[int, list[GoodsReceipt]] = {}
            for receipt in GoodsReceipt.select().where(
                (GoodsReceipt.channel_code == channel_code)
                & (GoodsReceipt.batch_date == batch_date)
            ).order_by(GoodsReceipt.receipt_key):
                goods_by_line.setdefault(receipt.line_no, []).append(receipt)
            cancel_by_line: dict[int, list[CancellationReceipt]] = {}
            for receipt in CancellationReceipt.select().where(
                (CancellationReceipt.channel_code == channel_code)
                & (CancellationReceipt.batch_date == batch_date)
            ).order_by(CancellationReceipt.receipt_key):
                cancel_by_line.setdefault(receipt.line_no, []).append(receipt)
            manual_entries = list(
                ManualEntry.select().where(
                    (ManualEntry.channel_code == channel_code)
                    & (ManualEntry.batch_date == batch_date)
                ).order_by(ManualEntry.created_seq, ManualEntry.entry_ref)
            )
            manuals_by_line: dict[int, list[ManualEntry]] = {}
            for entry in manual_entries:
                linked = self._linked_manual_line(entry, staging_by_line, scope_lines)
                if linked is not None:
                    manuals_by_line.setdefault(linked, []).append(entry)

            all_lines = (
                scope_lines
                | set(manifest_by_line)
                | set(staging_by_line)
                | set(goods_by_line)
                | set(cancel_by_line)
                | set(manuals_by_line)
            )

            decisions: list[dict[str, Any]] = []
            for line_no in sorted(all_lines):
                decision = self._reconcile_line(
                    channel_code=channel_code,
                    batch_date=batch_date,
                    line_no=line_no,
                    manifest=manifest_by_line.get(line_no),
                    staging=staging_by_line.get(line_no),
                    goods=goods_by_line.get(line_no, []),
                    cancellations=cancel_by_line.get(line_no, []),
                    manuals=manuals_by_line.get(line_no, []),
                    event_seq=event_seq,
                )
                decisions.append(decision)
        return {
            "channel_code": channel_code,
            "batch_date": batch_date,
            "decisions": decisions,
        }

    def _reconcile_line(
        self,
        *,
        channel_code: str,
        batch_date: str,
        line_no: int,
        manifest: ManifestItem | None,
        staging: StagingLine | None,
        goods: list[GoodsReceipt],
        cancellations: list[CancellationReceipt],
        manuals: list[ManualEntry],
        event_seq: int,
    ) -> dict[str, Any]:
        confirmed_manuals = [entry for entry in manuals if entry.confirmed]
        authoritative_manual = confirmed_manuals[-1] if confirmed_manuals else (manuals[-1] if manuals else None)

        seal_keys: list[str] = []
        if manifest is not None:
            seal_keys.append(manifest.seal_key)
        if staging is not None:
            seal_keys.append(staging.seal_key)
        seal_keys.extend(receipt.seal_key for receipt in goods)
        seal_keys.extend(receipt.seal_key for receipt in cancellations)
        seal_keys.extend(entry.seal_key for entry in manuals)
        seal_keys = list(dict.fromkeys(seal_keys))

        order_no = staging.order_no if staging is not None else (
            authoritative_manual.order_no if authoritative_manual is not None else None
        )

        if cancellations:
            decision = DECISION_CANCELED
            status = STATUS_CANCELED
            reason = "cancellation_receipt_adjudicated"
            if staging is not None:
                source = SOURCE_BATCH
                payload = json.loads(staging.payload_json)
            elif confirmed_manuals:
                source = SOURCE_MANUAL
                payload = json.loads(authoritative_manual.payload_json)
            elif goods:
                source = SOURCE_EVIDENCE
                payload = json.loads(goods[-1].payload_json)
            else:
                source = SOURCE_EVIDENCE
                payload = {}
        elif confirmed_manuals:
            decision = DECISION_POSTED_MANUAL
            status = STATUS_POSTED
            source = SOURCE_MANUAL
            reason = "confirmed_manual_supplement_authoritative"
            payload = json.loads(authoritative_manual.payload_json)
        elif staging is not None:
            decision = DECISION_POSTED_BATCH
            status = STATUS_POSTED
            source = SOURCE_BATCH
            reason = "staging_batch_input"
            payload = json.loads(staging.payload_json)
        elif manifest is not None:
            decision = DECISION_LISTED_ONLY
            status = STATUS_POSTED
            source = SOURCE_EVIDENCE
            reason = "manifest_listed_awaiting_input"
            payload = {}
        else:
            decision = DECISION_AWAITING
            status = STATUS_POSTED
            source = SOURCE_EVIDENCE
            reason = "awaiting_evidence"
            payload = {}

        if confirmed_manuals and staging is not None:
            manual_payload = json.loads(authoritative_manual.payload_json)
            batch_payload = json.loads(staging.payload_json)
            diffs = field_diffs(manual_payload, batch_payload)
            if diffs:
                discrepancy_key = (
                    f"discrepancy:{channel_code}:{batch_date}:{line_no}:"
                    f"{authoritative_manual.entry_ref}:{staging.seal_key}"
                )
                DiscrepancyRecord.get_or_create(
                    discrepancy_key=discrepancy_key,
                    defaults={
                        "channel_code": channel_code,
                        "batch_date": batch_date,
                        "line_no": line_no,
                        "order_no": authoritative_manual.order_no,
                        "manual_entry_ref": authoritative_manual.entry_ref,
                        "manual_seal_key": authoritative_manual.seal_key,
                        "staging_seal_key": staging.seal_key,
                        "field_diffs_json": canonical_json(diffs),
                        "status": "preserved",
                    },
                )

        account_key_value = account_key(channel_code, batch_date, line_no)
        if decision in (DECISION_POSTED_BATCH, DECISION_POSTED_MANUAL, DECISION_CANCELED):
            version, changed = self._sync_account_line(
                account_key_value=account_key_value,
                channel_code=channel_code,
                batch_date=batch_date,
                line_no=line_no,
                order_no=order_no,
                status=status,
                source=source,
                payload=payload,
                reason=reason,
                evidence_keys=seal_keys,
                event_seq=event_seq,
            )
        else:
            version = 0
            changed = False

        disposition, _ = LineDisposition.get_or_create(
            disposition_key=disposition_key(channel_code, batch_date, line_no),
            defaults={
                "channel_code": channel_code,
                "batch_date": batch_date,
                "line_no": line_no,
                "decision": decision,
                "reason": reason,
                "evidence_keys_json": canonical_json(seal_keys),
                "updated_seq": event_seq,
            },
        )
        disposition.decision = decision
        disposition.reason = reason
        disposition.evidence_keys_json = canonical_json(seal_keys)
        disposition.updated_seq = event_seq
        disposition.save()

        return {
            "line_no": line_no,
            "decision": decision,
            "status": status,
            "source": source,
            "account_key": account_key_value,
            "account_version": version,
            "changed": changed,
            "evidence_seal_keys": seal_keys,
        }

    def _sync_account_line(
        self,
        *,
        account_key_value: str,
        channel_code: str,
        batch_date: str,
        line_no: int,
        order_no: str | None,
        status: str,
        source: str,
        payload: dict[str, Any],
        reason: str,
        evidence_keys: list[str],
        event_seq: int,
    ) -> tuple[int, bool]:
        payload_text = canonical_json(payload)
        lineage_text = canonical_json(evidence_keys)
        row = AccountLine.get_or_none(AccountLine.account_key == account_key_value)

        if row is not None and row.frozen_release_key:
            if (row.status, row.source, row.payload_json) != (status, source, payload_text):
                self._quarantine_late_correction(
                    row=row,
                    channel_code=channel_code,
                    batch_date=batch_date,
                    line_no=line_no,
                    incoming_payload=payload,
                    incoming_seal_key=evidence_keys[-1] if evidence_keys else "",
                    event_seq=event_seq,
                )
            row.evidence_keys_json = lineage_text
            row.updated_seq = event_seq
            row.save()
            return row.current_version, False

        if row is None:
            AccountLine.create(
                account_key=account_key_value,
                channel_code=channel_code,
                batch_date=batch_date,
                line_no=line_no,
                order_no=order_no,
                source=source,
                status=status,
                current_version=1,
                payload_json=payload_text,
                evidence_keys_json=lineage_text,
                updated_seq=event_seq,
            )
            AccountVersion.create(
                account_key=account_key_value,
                version=1,
                status=status,
                source=source,
                payload_json=payload_text,
                reason=reason,
                evidence_keys_json=lineage_text,
            )
            return 1, True

        if (row.status, row.source, row.payload_json) != (status, source, payload_text):
            new_version = row.current_version + 1
            row.status = status
            row.source = source
            row.payload_json = payload_text
            row.current_version = new_version
            if order_no is not None:
                row.order_no = order_no
            row.evidence_keys_json = lineage_text
            row.updated_seq = event_seq
            row.save()
            AccountVersion.create(
                account_key=account_key_value,
                version=new_version,
                status=status,
                source=source,
                payload_json=payload_text,
                reason=reason,
                evidence_keys_json=lineage_text,
            )
            return new_version, True

        row.evidence_keys_json = lineage_text
        row.updated_seq = event_seq
        row.save()
        return row.current_version, False

    def _quarantine_late_correction(
        self,
        *,
        row: AccountLine,
        channel_code: str,
        batch_date: str,
        line_no: int,
        incoming_payload: dict[str, Any],
        incoming_seal_key: str,
        event_seq: int,
    ) -> None:
        frozen_payload = json.loads(row.payload_json)
        diffs = field_diffs(frozen_payload, incoming_payload)
        correction_key = (
            f"late:{channel_code}:{batch_date}:{line_no}:{row.frozen_release_key}:{incoming_seal_key}"
        )
        LateCorrection.get_or_create(
            correction_key=correction_key,
            defaults={
                "channel_code": channel_code,
                "batch_date": batch_date,
                "line_no": line_no,
                "release_key": row.frozen_release_key,
                "incoming_seal_key": incoming_seal_key,
                "incoming_payload_json": canonical_json(incoming_payload),
                "field_diffs_json": canonical_json(diffs),
                "status": "quarantined_after_seal",
            },
        )

    # --------------------------------------------------------------- release

    def _release_scope(self, channel_code: str, batch_date: str, batch_no: int) -> dict[str, Any]:
        account_rows = list(
            AccountLine.select().where(
                (AccountLine.channel_code == channel_code)
                & (AccountLine.batch_date == batch_date)
            ).order_by(AccountLine.line_no)
        )
        dispositions = {
            item.line_no: item
            for item in LineDisposition.select().where(
                (LineDisposition.channel_code == channel_code)
                & (LineDisposition.batch_date == batch_date)
            )
        }
        discrepancy_keys = sorted(
            item.discrepancy_key
            for item in DiscrepancyRecord.select(DiscrepancyRecord.discrepancy_key).where(
                (DiscrepancyRecord.channel_code == channel_code)
                & (DiscrepancyRecord.batch_date == batch_date)
            )
        )
        lines = []
        for account in account_rows:
            disposition = dispositions.get(account.line_no)
            lines.append(
                {
                    "line_no": account.line_no,
                    "account_key": account.account_key,
                    "order_no": account.order_no,
                    "decision": disposition.decision if disposition else None,
                    "status": account.status,
                    "source": account.source,
                    "version": account.current_version,
                    "payload_sha256": sha256_text(account.payload_json),
                    "evidence_seal_keys": json.loads(account.evidence_keys_json),
                }
            )
        return {
            "channel_code": channel_code,
            "batch_date": batch_date,
            "batch_no": batch_no,
            "lines": lines,
            "discrepancy_keys": discrepancy_keys,
        }

    def advance_if_complete(
        self, channel_code: str, batch_date: str, *, event_seq: int = 0
    ) -> BatchRelease | None:
        """Advance the channel's visible batch pointer only when evidence is complete."""
        self.reconcile(channel_code, batch_date, event_seq=event_seq)
        status = self.completion_status(channel_code, batch_date)
        if not status["ready"]:
            return None
        batch_no = status["batch_no"]
        key = release_key(channel_code, batch_date, batch_no)
        existing = BatchRelease.get_or_none(BatchRelease.release_key == key)
        if existing is not None:
            return existing
        scope = self._release_scope(channel_code, batch_date, batch_no)
        release = BatchRelease.create(
            release_key=key,
            channel_code=channel_code,
            batch_date=batch_date,
            batch_no=batch_no,
            scope_json=canonical_json(scope),
            created_seq=event_seq,
        )
        state = ChannelBatchState.get(
            ChannelBatchState.state_key == state_key(channel_code, batch_date)
        )
        state.visible_batch_no = batch_no + 1
        state.save()
        for account in AccountLine.select().where(
            (AccountLine.channel_code == channel_code)
            & (AccountLine.batch_date == batch_date)
        ):
            account.frozen_release_key = key
            account.save()
        return release

    # ---------------------------------------------------------------- trace

    def trace_line(self, channel_code: str, batch_date: str, line_no: int) -> dict[str, Any]:
        """Follow a receivable line from sealed evidence to its ledger versions."""
        account = AccountLine.get_or_none(
            AccountLine.account_key == account_key(channel_code, batch_date, line_no)
        )
        versions = [
            {
                "version": version.version,
                "status": version.status,
                "source": version.source,
                "payload": json.loads(version.payload_json),
                "reason": version.reason,
                "evidence_seal_keys": json.loads(version.evidence_keys_json),
            }
            for version in AccountVersion.select()
            .where(AccountVersion.account_key == account_key(channel_code, batch_date, line_no))
            .order_by(AccountVersion.version)
        ]
        seal_keys: set[str] = set()
        manifest = ManifestItem.get_or_none(
            ManifestItem.manifest_key == manifest_key(channel_code, batch_date, line_no)
        )
        staging = StagingLine.get_or_none(
            StagingLine.staging_key == staging_key(channel_code, batch_date, line_no)
        )
        goods = list(GoodsReceipt.select().where(
            (GoodsReceipt.channel_code == channel_code)
            & (GoodsReceipt.batch_date == batch_date)
            & (GoodsReceipt.line_no == line_no)
        ))
        cancellations = list(CancellationReceipt.select().where(
            (CancellationReceipt.channel_code == channel_code)
            & (CancellationReceipt.batch_date == batch_date)
            & (CancellationReceipt.line_no == line_no)
        ))
        manuals = list(ManualEntry.select().where(
            (ManualEntry.channel_code == channel_code)
            & (ManualEntry.batch_date == batch_date)
        ))
        linked_manuals = [
            entry for entry in manuals
            if entry.line_no == line_no
            or (staging is not None and staging.order_no == entry.order_no)
            or str(line_no) == str(entry.order_no)
        ]
        for record in [manifest, staging]:
            if record is not None:
                seal_keys.add(record.seal_key)
        for record in goods + cancellations + linked_manuals:
            seal_keys.add(record.seal_key)
        seals = [
            {
                "seal_key": seal.seal_key,
                "kind": seal.kind,
                "content_sha256": seal.content_sha256,
                "payload": json.loads(seal.payload_json),
            }
            for seal in EvidenceSeal.select().where(EvidenceSeal.seal_key << sorted(seal_keys)).order_by(EvidenceSeal.event_seq)
        ]
        discrepancies = [
            {
                "discrepancy_key": record.discrepancy_key,
                "manual_entry_ref": record.manual_entry_ref,
                "manual_seal_key": record.manual_seal_key,
                "staging_seal_key": record.staging_seal_key,
                "field_diffs": json.loads(record.field_diffs_json),
                "status": record.status,
            }
            for record in DiscrepancyRecord.select().where(
                (DiscrepancyRecord.channel_code == channel_code)
                & (DiscrepancyRecord.batch_date == batch_date)
                & (DiscrepancyRecord.line_no == line_no)
            )
        ]
        disposition = LineDisposition.get_or_none(
            LineDisposition.disposition_key == disposition_key(channel_code, batch_date, line_no)
        )
        return {
            "channel_code": channel_code,
            "batch_date": batch_date,
            "line_no": line_no,
            "disposition": None if disposition is None else {
                "decision": disposition.decision,
                "reason": disposition.reason,
                "evidence_seal_keys": json.loads(disposition.evidence_keys_json),
            },
            "account": None if account is None else {
                "account_key": account.account_key,
                "order_no": account.order_no,
                "source": account.source,
                "status": account.status,
                "current_version": account.current_version,
                "payload": json.loads(account.payload_json),
                "frozen_release_key": account.frozen_release_key,
            },
            "versions": versions,
            "manifest": None if manifest is None else {
                "line_type": manifest.line_type, "seal_key": manifest.seal_key,
            },
            "staging": None if staging is None else {
                "version": staging.version,
                "order_no": staging.order_no,
                "payload": json.loads(staging.payload_json),
                "seal_key": staging.seal_key,
            },
            "goods_receipts": [
                {"receipt_key": item.receipt_key, "payload": json.loads(item.payload_json), "seal_key": item.seal_key}
                for item in goods
            ],
            "cancellation_receipts": [
                {"receipt_key": item.receipt_key, "payload": json.loads(item.payload_json), "seal_key": item.seal_key}
                for item in cancellations
            ],
            "manual_entries": [
                {"entry_ref": item.entry_ref, "confirmed": item.confirmed,
                 "payload": json.loads(item.payload_json), "seal_key": item.seal_key}
                for item in linked_manuals
            ],
            "discrepancies": discrepancies,
            "seals": seals,
        }

    def effective_receivable_lines(self, channel_code: str, batch_date: str) -> list[dict[str, Any]]:
        """The lines actually booked as receivable after adjudication."""
        rows = AccountLine.select().where(
            (AccountLine.channel_code == channel_code)
            & (AccountLine.batch_date == batch_date)
            & (AccountLine.status == STATUS_POSTED)
        ).order_by(AccountLine.line_no)
        return [
            {
                "line_no": row.line_no,
                "account_key": row.account_key,
                "order_no": row.order_no,
                "source": row.source,
                "version": row.current_version,
                "payload": json.loads(row.payload_json),
            }
            for row in rows
        ]

    # -------------------------------------------------------------- snapshot

    def result_snapshot(self) -> dict[str, Any]:
        """Canonical, order-independent view used for swap/replay equivalence."""
        snapshot: dict[str, Any] = {
            "channels": sorted(
                (channel.channel_code, channel.channel_name)
                for channel in Channel.select()
            ),
            "channel_states": sorted(
                (state.channel_code, state.batch_date, state.visible_batch_no)
                for state in ChannelBatchState.select()
            ),
            "releases": sorted(
                (
                    release.release_key,
                    release.channel_code,
                    release.batch_date,
                    release.batch_no,
                    canonical_json(json.loads(release.scope_json)),
                )
                for release in BatchRelease.select()
            ),
            "manual_entries": sorted(
                (
                    entry.entry_ref,
                    entry.channel_code,
                    entry.batch_date,
                    entry.line_no,
                    entry.order_no,
                    int(entry.confirmed),
                    entry.operator,
                    entry.payload_json,
                )
                for entry in ManualEntry.select()
            ),
            "account_lines": sorted(
                (
                    account.account_key,
                    account.channel_code,
                    account.batch_date,
                    account.line_no,
                    account.order_no,
                    account.source,
                    account.status,
                    account.current_version,
                    account.payload_json,
                    account.frozen_release_key or "",
                )
                for account in AccountLine.select()
            ),
            "account_current_versions": sorted(
                (
                    version.account_key,
                    version.version,
                    version.status,
                    version.source,
                    version.payload_json,
                    version.reason,
                )
                for version in AccountVersion.select()
                if version.version
                == AccountLine.get(AccountLine.account_key == version.account_key).current_version
            ),
            "dispositions": sorted(
                (item.disposition_key, item.channel_code, item.batch_date, item.line_no,
                 item.decision, item.reason or "")
                for item in LineDisposition.select()
            ),
            "discrepancies": sorted(
                (
                    item.discrepancy_key,
                    item.channel_code,
                    item.batch_date,
                    item.line_no,
                    item.manual_entry_ref,
                    item.manual_seal_key,
                    item.staging_seal_key,
                    item.field_diffs_json,
                    item.status,
                )
                for item in DiscrepancyRecord.select()
            ),
            "late_corrections": sorted(
                (item.correction_key, item.line_no, item.release_key, item.incoming_seal_key, item.status)
                for item in LateCorrection.select()
            ),
            "seals": sorted(
                (seal.seal_key, seal.kind, seal.channel_code, seal.batch_date,
                 seal.line_no if seal.line_no is not None else -1, seal.content_sha256)
                for seal in EvidenceSeal.select()
            ),
            "manifest": sorted(
                (item.manifest_key, item.channel_code, item.batch_date, item.line_no,
                 item.line_type, item.seal_key)
                for item in ManifestItem.select()
            ),
            "staging": sorted(
                (item.staging_key, item.channel_code, item.batch_date, item.line_no,
                 item.order_no or "", item.version, item.payload_json, item.seal_key)
                for item in StagingLine.select()
            ),
            "goods_receipts": sorted(
                (item.receipt_key, item.channel_code, item.batch_date, item.line_no, item.seal_key)
                for item in GoodsReceipt.select()
            ),
            "cancellation_receipts": sorted(
                (item.receipt_key, item.channel_code, item.batch_date, item.line_no, item.seal_key)
                for item in CancellationReceipt.select()
            ),
        }
        return snapshot

    def table_counts(self) -> dict[str, int]:
        return {
            model._meta.table_name: model.select().count()
            for model in MODELS
        }
