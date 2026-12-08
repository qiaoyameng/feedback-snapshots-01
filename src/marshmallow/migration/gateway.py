"""Compatibility gateway exposing old (v1) and new (v2) metering interfaces.

The gateway is the single entry point used by the acceptance verification:

* :meth:`CompatibilityGateway.handle_v1` accepts the old flat-grams request;
* :meth:`CompatibilityGateway.handle_v2` accepts the new amount+unit request;
* :meth:`CompatibilityGateway.handle` auto-detects the generation;
* :meth:`old_report` emits the genuine old-style report rows (numeric grams);
* :meth:`new_ledger` emits the new-style ledger rows (``quantity`` sub-object);
* :meth:`reconcile` proves old report and new ledger describe the same entities;
* :meth:`rollback_v1_requests` exports explicit old-version replay payloads,
  including explicit clear tombstones (never an omitted quantity field).

Requests for entities outside the configured :class:`MigrationCohort` take the
lean legacy fast path: one cohort membership check then the original v1 handler.
They never enter reconciliation, journaling, or Decimal conversion, which keeps
the p95 of normal non-migrating old requests within the migration budget.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from .ledger import ReconciliationLedger, utc_now_iso
from .model import (
    ApplyOutcome,
    CommandKind,
    EntityId,
    EntityState,
    EntityStatus,
    IntakeCommand,
    Outcome,
    Source,
)
from .quantity import Quantity, Unit, grams_as_native, parse_unit, plain_str
from .wire import (
    conflict_schema,
    detect_version,
    is_explicit_revocation,
    new_ledger_row_schema,
    new_request_schema,
    old_report_row_schema,
    old_request_schema,
)

Clock = Callable[[], str]


@dataclass(frozen=True)
class MigrationCohort:
    """Scope of entities taking the full dual-write reconciliation path.

    ``warehouses=None`` / ``devices=None`` mean "all".  An empty frozenset means
    "none" for that dimension.
    """

    warehouses: frozenset[str] | None = None
    devices: frozenset[str] | None = None

    @classmethod
    def all(cls) -> MigrationCohort:
        return cls(None, None)

    @classmethod
    def none(cls) -> MigrationCohort:
        return cls(frozenset(), frozenset())

    def allows(self, warehouse: str, device: str) -> bool:
        warehouse_allowed = self.warehouses is None or warehouse in self.warehouses
        device_allowed = self.devices is None or device in self.devices
        return warehouse_allowed and device_allowed


class LegacyOldEndpoint:
    """The pre-migration old endpoint behavior used by the cohort fast path.

    It validates the flat grams payload exactly as the old service did and keeps
    a simple latest-value table.  It intentionally has no reconciliation, no
    history and no unit layer -- this is the baseline for the p95 budget.
    """

    def __init__(self) -> None:
        self.records: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.request_count = 0

    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = old_request_schema.load(payload)
        self.request_count += 1
        key = (
            data["warehouse_id"],
            data["device_id"],
            data["item_id"],
            data.get("metric", "weight"),
        )
        revoke = is_explicit_revocation(data, payload)
        if revoke:
            grams_value: Any = None
            status = "cleared"
        elif "grams" in payload:
            # Present field: a number is a measurement; explicit null is clear.
            grams_value = data.get("grams")
            status = "cleared" if grams_value is None else "valued"
        else:
            # Omitted field: the old endpoint keeps the previous reading.
            existing = self.records.get(key)
            grams_value = existing["grams"] if existing is not None else None
            status = existing["status"] if existing is not None else "absent"
        record = {
            "request_id": data["request_id"],
            "warehouse_id": key[0],
            "device_id": key[1],
            "item_id": key[2],
            "metric": key[3],
            "grams": grams_as_native(_to_decimal(grams_value)),
            "status": status,
        }
        self.records[key] = record
        return {"ok": True, "api": "v1", "path": "legacy", **record}


def _to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Quantity(value, Unit.GRAM).to_grams()


@dataclass
class ReconciliationReport:
    warehouse: str | None
    old_rows: list[dict[str, Any]]
    new_rows: list[dict[str, Any]]
    matched: list[dict[str, Any]] = field(default_factory=list)
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    missing_in_old: list[dict[str, Any]] = field(default_factory=list)
    missing_in_new: list[dict[str, Any]] = field(default_factory=list)

    @property
    def consistent(self) -> bool:
        return (
            not self.mismatches and not self.missing_in_old and not self.missing_in_new
        )


class CompatibilityGateway:
    """Dual-version gateway with a canonical reconciliation ledger."""

    def __init__(
        self,
        ledger: ReconciliationLedger | str | Path | None = None,
        *,
        cohort: MigrationCohort | None = None,
        display_unit: Unit | str = Unit.KILOGRAM,
        clock: Clock = utc_now_iso,
    ) -> None:
        if isinstance(ledger, (str, Path)):
            self.ledger = ReconciliationLedger(ledger, clock=clock)
        elif ledger is None:
            self.ledger = ReconciliationLedger(clock=clock)
        else:
            self.ledger = ledger
        self.cohort = cohort if cohort is not None else MigrationCohort.all()
        self.display_unit = parse_unit(display_unit)
        self._clock = clock
        self.legacy = LegacyOldEndpoint()

    # ------------------------------------------------------------- entry points

    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        version = detect_version(payload)
        if version == "v2":
            return self.handle_v2(payload)
        return self.handle_v1(payload)

    def handle_v1(self, payload: dict[str, Any]) -> dict[str, Any]:
        warehouse = payload.get("warehouse_id")
        device = payload.get("device_id")
        if (
            isinstance(warehouse, str)
            and isinstance(device, str)
            and self.cohort.allows(warehouse, device)
        ):
            data = old_request_schema.load(payload)
            entity = self._entity_from_data(data)
            command = self._build_v1_command(payload, data, entity)
            outcome = self.ledger.apply(command)
            return self._write_response(Source.V1, payload, outcome)
        # Non-cohort traffic takes the untouched legacy path.  Malformed id
        # types also land here so the schema raises the precise validation error.
        return self.legacy.handle(payload)

    def handle_v2(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = new_request_schema.load(payload)
        entity = self._entity_from_data(data)
        command = self._build_v2_command(payload, data, entity)
        outcome = self.ledger.apply(command)
        return self._write_response(Source.V2, payload, outcome)

    # ------------------------------------------------------------ command build

    def _entity_from_data(self, data: dict[str, Any]) -> EntityId:
        return EntityId(
            warehouse=data["warehouse_id"],
            device=data["device_id"],
            item=data["item_id"],
            metric=data.get("metric") or "weight",
        )

    def _build_v1_command(
        self,
        raw: dict[str, Any],
        data: dict[str, Any],
        entity: EntityId,
    ) -> IntakeCommand:
        stamp = self._clock()
        request_id = data["request_id"]
        if is_explicit_revocation(data, raw):
            return IntakeCommand(
                request_id, Source.V1, entity, CommandKind.REVOKE, stamp, raw
            )
        if "grams" not in raw:
            # Field omitted (e.g. a rollback envelope that dropped it): no
            # measurement opinion; the ledger preserves the current state.
            return IntakeCommand(
                request_id, Source.V1, entity, CommandKind.NOOP, stamp, raw
            )
        grams_value = data.get("grams")
        if grams_value is None:
            # Explicit JSON null on the flat field is an explicit clear.
            return IntakeCommand(
                request_id, Source.V1, entity, CommandKind.REVOKE, stamp, raw
            )
        quantity = Quantity(grams_value, Unit.GRAM)
        return IntakeCommand(
            request_id,
            Source.V1,
            entity,
            CommandKind.MEASURE,
            stamp,
            raw,
            quantity=quantity.wire(),
            grams=plain_str(quantity.to_grams()),
        )

    def _build_v2_command(
        self,
        raw: dict[str, Any],
        data: dict[str, Any],
        entity: EntityId,
    ) -> IntakeCommand:
        stamp = self._clock()
        request_id = data["request_id"]
        if is_explicit_revocation(data, raw):
            return IntakeCommand(
                request_id, Source.V2, entity, CommandKind.REVOKE, stamp, raw
            )
        if "quantity" not in raw:
            # The nested sub-object is absent: this request has no quantity
            # opinion (the "未出席的子项" case).
            return IntakeCommand(
                request_id, Source.V2, entity, CommandKind.NOOP, stamp, raw
            )
        quantity_data = data.get("quantity")
        if quantity_data is None:
            # ``quantity: null`` is an explicit revocation, distinct from the
            # sub-object being absent.
            return IntakeCommand(
                request_id, Source.V2, entity, CommandKind.REVOKE, stamp, raw
            )
        quantity = Quantity(quantity_data["amount"], parse_unit(quantity_data["unit"]))
        return IntakeCommand(
            request_id,
            Source.V2,
            entity,
            CommandKind.MEASURE,
            stamp,
            raw,
            quantity=quantity.wire(),
            grams=plain_str(quantity.to_grams()),
        )

    # -------------------------------------------------------------- responses

    def _old_row_dict(self, state: EntityState) -> dict[str, Any]:
        return {
            **state.entity.wire(),
            "status": state.status.value,
            "grams": state.canonical_grams,
            "updated_at": state.updated_at,
            "revoked_at": state.revoked_at,
        }

    def _new_row_dict(
        self, state: EntityState, unit: Unit | str | None = None
    ) -> dict[str, Any]:
        display = parse_unit(unit) if unit is not None else self.display_unit
        quantity_out: dict[str, str] | None = None
        if state.status is EntityStatus.VALUED and state.canonical_grams is not None:
            quantity_out = (
                Quantity(state.canonical_grams, Unit.GRAM).as_unit(display).wire()
            )
        return {
            **state.entity.wire(),
            "status": state.status.value,
            "quantity": quantity_out,
            "canonical_grams": state.canonical_grams,
            "canonical_source": state.canonical_source.value
            if state.canonical_source
            else None,
            "sources": [source.value for source in state.claims],
            "version": state.version,
            "updated_at": state.updated_at,
            "revoked_at": state.revoked_at,
        }

    def _write_response(
        self,
        source: Source,
        payload: dict[str, Any],
        outcome: ApplyOutcome,
    ) -> dict[str, Any]:
        state = self.ledger.get_state(outcome.entity)
        old_row = (
            old_report_row_schema.dump(self._old_row_dict(state)) if state else None
        )
        new_row = (
            new_ledger_row_schema.dump(self._new_row_dict(state)) if state else None
        )
        conflict = (
            conflict_schema.dump(outcome.conflict.to_dict())
            if outcome.conflict
            else None
        )
        response: dict[str, Any] = {
            "ok": outcome.outcome != Outcome.CONFLICT,
            "api": source.value,
            "request_id": outcome.request_id,
            "outcome": outcome.outcome.value,
            "duplicate": outcome.duplicate,
            "equivalent": outcome.equivalent,
            "message": outcome.message,
            "entity": outcome.entity.wire(),
            "old_response": old_row,
            "new_response": new_row,
            "conflict": conflict,
        }
        if outcome.outcome is Outcome.CONFLICT:
            # Conflict is a first-class business finding, not a transport error.
            response["ok"] = False
        return response

    # ------------------------------------------------------------------ views

    def old_report(
        self,
        warehouse_id: str | None = None,
        device_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the genuine old-style report: one flat grams row per entity."""
        states = self.ledger.states(warehouse=warehouse_id, device=device_id)
        return old_report_row_schema.dump(
            [self._old_row_dict(state) for state in states], many=True
        )

    def new_ledger(
        self,
        warehouse_id: str | None = None,
        device_id: str | None = None,
        *,
        unit: Unit | str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the new-style ledger: amount-style quantity sub-object rows."""
        states = self.ledger.states(warehouse=warehouse_id, device=device_id)
        return new_ledger_row_schema.dump(
            [self._new_row_dict(state, unit=unit) for state in states], many=True
        )

    def conflicts(
        self, *, warehouse_id: str | None = None, open_only: bool = False
    ) -> list[dict[str, Any]]:
        records = self.ledger.conflicts(
            warehouse=warehouse_id, include_resolved=not open_only
        )
        return conflict_schema.dump(
            [conflict.to_dict() for conflict in records], many=True
        )

    def history(self, entity: EntityId) -> list[dict[str, Any]]:
        return [event.to_dict() for event in self.ledger.history(entity)]

    def reconcile(self, warehouse_id: str | None = None) -> ReconciliationReport:
        """Cross-check old report against new ledger for the same entities."""
        old_rows = self.old_report(warehouse_id)
        new_rows = self.new_ledger(warehouse_id)
        old_index = {self._row_key(row): row for row in old_rows}
        new_index = {self._row_key(row): row for row in new_rows}
        report = ReconciliationReport(
            warehouse=warehouse_id, old_rows=old_rows, new_rows=new_rows
        )
        for key in sorted(set(old_index) | set(new_index)):
            old_row = old_index.get(key)
            new_row = new_index.get(key)
            if old_row is None:
                report.missing_in_old.append(new_index[key])
                continue
            if new_row is None:
                report.missing_in_new.append(old_index[key])
                continue
            problem = self._compare_rows(old_row, new_row)
            if problem is None:
                report.matched.append({"key": key, "old": old_row, "new": new_row})
            else:
                report.mismatches.append(
                    {"key": key, "reason": problem, "old": old_row, "new": new_row}
                )
        return report

    @staticmethod
    def _row_key(row: dict[str, Any]) -> tuple[str, str, str, str]:
        return (
            row["warehouse_id"],
            row["device_id"],
            row["item_id"],
            row.get("metric", "weight"),
        )

    @staticmethod
    def _compare_rows(old_row: dict[str, Any], new_row: dict[str, Any]) -> str | None:
        if old_row["status"] != new_row["status"]:
            return f"status mismatch old={old_row['status']} new={new_row['status']}"
        if old_row["status"] == "cleared":
            if old_row["grams"] is not None or new_row["quantity"] is not None:
                return "cleared entity must be empty on both views"
            return None
        old_grams = Decimal(str(old_row["grams"]))
        canonical = Decimal(str(new_row["canonical_grams"]))
        if old_grams != canonical:
            return f"grams mismatch old_report={old_grams} new_canonical={canonical}"
        quantity = new_row["quantity"]
        if quantity is None:
            return "valued entity missing new quantity sub-object"
        round_trip = Quantity(quantity["amount"], quantity["unit"]).to_grams()
        if round_trip != canonical:
            return f"new quantity {quantity} does not convert back to {canonical} g"
        return None

    # --------------------------------------------------------------- rollback

    def rollback_v1_requests(
        self, warehouse_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Export old-version requests that reconstruct the current ledger.

        Valued entities export their canonical grams as a native number.  Cleared
        entities export an *explicit* clear (``grams: null`` plus
        ``revoke: true``); the quantity field is never silently omitted for a
        record that has state.  Entities with no state are skipped.
        """
        payloads: list[dict[str, Any]] = []
        for state in self.ledger.states(warehouse=warehouse_id):
            ids = state.entity.wire()
            stamp_part = f"v{state.version}"
            if state.status is EntityStatus.CLEARED:
                payloads.append(
                    {
                        "request_id": f"rollback-clear-{state.entity.key()[0]}-"
                        f"{state.entity.device}-{state.entity.item}-{state.entity.metric}-{stamp_part}",
                        **ids,
                        "grams": None,
                        "revoke": True,
                        "action": "revoke",
                        "_rollback": True,
                    }
                )
            elif (
                state.status is EntityStatus.VALUED
                and state.canonical_grams is not None
            ):
                payloads.append(
                    {
                        "request_id": f"rollback-write-{state.entity.key()[0]}-"
                        f"{state.entity.device}-{state.entity.item}-{state.entity.metric}-{stamp_part}",
                        **ids,
                        "grams": grams_as_native(state.canonical_grams),
                        "revoke": False,
                        "_rollback": True,
                    }
                )
        return payloads

    def replay_rollback(
        self, target: CompatibilityGateway, warehouse_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Replay this gateway's rollback payloads through ``target`` (a fresh old system)."""
        return [
            target.handle_v1(dict(payload))
            for payload in self.rollback_v1_requests(warehouse_id)
        ]
