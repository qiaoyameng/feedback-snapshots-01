"""Tortoise-backed ingestion, projection and reporting service."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from tortoise import Tortoise
from tortoise.exceptions import IntegrityError
from tortoise.transactions import in_transaction

from transfer_reconcile.models import (
    InboundReceipt,
    LedgerEvent,
    ReportArchive,
    TransferRecord,
)
from transfer_reconcile.reconcile import (
    REVISION,
    SNAPSHOT,
    SNAPSHOT_COVERAGE,
    UNSET,
    project_all,
)

MODELS_MODULE = "transfer_reconcile.models"


@dataclass
class ReceiptResult:
    event_uid: str
    accepted: bool
    duplicate: bool
    reason: str | None = None


class LedgerService:
    """Application service; one instance per running application."""

    def __init__(self, db_url: str = "sqlite://:memory:") -> None:
        self.db_url = db_url

    async def init(self) -> None:
        await Tortoise.init(
            db_url=self.db_url,
            modules={"reconcile": [MODELS_MODULE]},
        )
        await Tortoise.generate_schemas()

    async def close(self) -> None:
        await Tortoise.close_connections()

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------

    async def _next_arrival_seq(self, conn: Any) -> int:
        last = await LedgerEvent.all().using_db(conn).order_by("-arrival_seq").first()
        return (last.arrival_seq + 1) if last is not None else 1

    async def _record_receipt(
        self,
        event_uid: str,
        accepted: bool,
        duplicate: bool,
        reason: str | None,
        payload: dict[str, Any],
    ) -> None:
        await InboundReceipt.create(
            event_uid=event_uid,
            accepted=accepted,
            duplicate=duplicate,
            reason=reason,
            payload=payload,
        )

    async def ingest_revision(
        self,
        event_uid: str,
        order_code: str,
        seq: int,
        *,
        region: str | None = None,
        status: Any = UNSET,
        destination: Any = UNSET,
        clear_destination: bool = False,
        can_clear_destination: bool = False,
        doc_time: Any = None,
        payload: dict[str, Any] | None = None,
    ) -> ReceiptResult:
        """Ingest one named-order revision (the only field-clearing channel)."""
        body = payload or {}
        if await LedgerEvent.filter(event_uid=event_uid).exists():
            await self._record_receipt(event_uid, False, True, "duplicate event_uid", body)
            return ReceiptResult(event_uid, False, True, "duplicate event_uid")

        try:
            async with in_transaction() as conn:
                arrival_seq = await self._next_arrival_seq(conn)
                await LedgerEvent.create(
                    using_db=conn,
                    event_uid=event_uid,
                    order_code=order_code,
                    doc_type=REVISION,
                    region=region,
                    seq=seq,
                    arrival_seq=arrival_seq,
                    doc_time=doc_time,
                    status=None if status is UNSET else status,
                    status_provided=status is not UNSET,
                    destination=None if destination is UNSET else destination,
                    destination_provided=destination is not UNSET,
                    clear_destination=clear_destination,
                    can_clear_destination=can_clear_destination,
                    payload=body,
                )
                await self._record_receipt(event_uid, True, False, None, body)
        except IntegrityError:
            # Concurrent retry with the same event_uid: still idempotent.
            await self._record_receipt(event_uid, False, True, "duplicate event_uid", body)
            return ReceiptResult(event_uid, False, True, "duplicate event_uid")

        await self.rebuild_projection()
        return ReceiptResult(event_uid, True, False)

    async def ingest_snapshot(
        self,
        event_uid: str,
        region: str,
        seq: int,
        rows: list[dict[str, Any]],
        *,
        complete: bool = True,
        doc_time: Any = None,
        payload: dict[str, Any] | None = None,
    ) -> ReceiptResult:
        """Ingest a regional (possibly full-coverage) snapshot.

        Each row is ``{"order_code": ..., "status": ..., "destination": ...}``
        with either field omitted when the dump does not provide it. When
        ``complete`` is true an internal coverage event records the present
        order list so replay can retire orders absent from the region.
        """
        body = payload or {"regions": region, "row_count": len(rows)}
        if await LedgerEvent.filter(event_uid=event_uid).exists():
            await self._record_receipt(event_uid, False, True, "duplicate event_uid", body)
            return ReceiptResult(event_uid, False, True, "duplicate event_uid")

        present = [row["order_code"] for row in rows]
        try:
            async with in_transaction() as conn:
                for row in rows:
                    arrival_seq = await self._next_arrival_seq(conn)
                    status = row.get("status", UNSET)
                    destination = row.get("destination", UNSET)
                    await LedgerEvent.create(
                        using_db=conn,
                        event_uid=f"{event_uid}:row:{row['order_code']}",
                        order_code=row["order_code"],
                        doc_type=SNAPSHOT,
                        region=region,
                        seq=seq,
                        arrival_seq=arrival_seq,
                        doc_time=doc_time,
                        status=None if status is UNSET else status,
                        status_provided=status is not UNSET,
                        destination=None if destination is UNSET else destination,
                        destination_provided=destination is not UNSET,
                        payload=dict(row),
                    )
                if complete:
                    arrival_seq = await self._next_arrival_seq(conn)
                    await LedgerEvent.create(
                        using_db=conn,
                        event_uid=f"{event_uid}:coverage",
                        order_code=None,
                        doc_type=SNAPSHOT_COVERAGE,
                        region=region,
                        seq=seq,
                        arrival_seq=arrival_seq,
                        doc_time=doc_time,
                        payload={"present": present, "complete": True},
                    )
                await self._record_receipt(event_uid, True, False, None, body)
        except IntegrityError:
            await self._record_receipt(event_uid, False, True, "duplicate event_uid", body)
            return ReceiptResult(event_uid, False, True, "duplicate event_uid")

        await self.rebuild_projection()
        return ReceiptResult(event_uid, True, False)

    # ------------------------------------------------------------------
    # Projection
    # ------------------------------------------------------------------

    async def _load_events(self, cutoff_event_id: int | None = None) -> list[LedgerEvent]:
        query = LedgerEvent.all()
        if cutoff_event_id is not None:
            query = query.filter(id__lte=cutoff_event_id)
        return await query.order_by("seq", "arrival_seq", "id")

    async def rebuild_projection(self) -> dict[str, dict[str, Any]]:
        """Replay the full stream and refresh the cached current account."""
        events = await self._load_events()
        states = project_all(events)

        async with in_transaction() as conn:
            for order_code, state in states.items():
                record, _ = await TransferRecord.get_or_create(
                    using_db=conn,
                    order_code=order_code,
                    defaults={"order_code": order_code},
                )
                record.is_active = state.is_active
                record.current_region = state.current_region
                record.status = state.status
                record.destination_warehouse = state.destination_warehouse
                record.pending_destination_review = state.pending_destination_review
                record.counted_in_inventory = state.counted_in_inventory
                record.inventory_region = state.inventory_region
                record.covered_by_snapshot = state.covered_by_snapshot
                record.last_event_uid = state.last_event_uid
                await record.save(using_db=conn)

        return {code: state.as_dict() for code, state in states.items()}

    async def current_account(self) -> list[dict[str, Any]]:
        """Current-state report straight from the projected table."""
        records = await TransferRecord.all().order_by("order_code")
        return [
            {
                "order_code": record.order_code,
                "is_active": record.is_active,
                "current_region": record.current_region,
                "status": record.status,
                "destination_warehouse": record.destination_warehouse,
                "pending_destination_review": record.pending_destination_review,
                "counted_in_inventory": record.counted_in_inventory,
                "inventory_region": record.inventory_region,
                "covered_by_snapshot": record.covered_by_snapshot,
                "last_event_uid": record.last_event_uid,
            }
            for record in records
        ]

    # ------------------------------------------------------------------
    # Point-in-time reporting
    # ------------------------------------------------------------------

    async def freeze_report(
        self,
        name: str,
        *,
        report_uid: str | None = None,
        cutoff_event_id: int | None = None,
    ) -> dict[str, Any]:
        """Freeze a report over events with id <= cutoff.

        The content is stored verbatim in ``ReportArchive``; events ingested
        afterwards (including late old documents) can never alter an archived
        report, so reports produced before and after the historical dump can
        never swap contents.
        """
        if cutoff_event_id is None:
            latest = await LedgerEvent.all().order_by("-id").first()
            cutoff_event_id = latest.id if latest is not None else 0

        events = await self._load_events(cutoff_event_id)
        states = project_all(events)
        content = {
            "name": name,
            "cutoff_event_id": cutoff_event_id,
            "orders": [state.as_dict() for _, state in sorted(states.items())],
        }
        report_uid = report_uid or f"report-{uuid.uuid4().hex}"
        await ReportArchive.create(
            report_uid=report_uid,
            name=name,
            cutoff_event_id=cutoff_event_id,
            content=content,
        )
        return content

    async def read_report(self, report_uid: str) -> dict[str, Any]:
        archive = await ReportArchive.get(report_uid=report_uid)
        return archive.content
