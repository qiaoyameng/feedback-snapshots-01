"""Reconciliation ledger for dual-generation metering traffic.

The ledger is an append-only event journal plus an in-memory projection.  It
implements the migration invariants:

* equivalent v1/v2 claims collapse to **one** canonical entity record (the two
  sources are retained as provenance claims, never as duplicate stock rows);
* non-equivalent claims produce a :class:`~marshmallow.migration.model.ConflictRecord`
  naming both sources and both normalized values;
* only an explicit ``revoke`` command empties the canonical quantity and installs
  a durable cleared tombstone;
* a ``noop`` command (quantity field/sub-object absent) leaves state untouched --
  history is never replayed into a missing field;
* identity includes device, so another device's same-named quantity is isolated;
* every command carries a ``request_id``; interleaved retries are applied once
  and return the recorded outcome.

Persistence is a JSONL journal.  Opening a ledger at the same path replays the
journal, which gives genuine close/reopen verification without an external
database.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

from .model import (
    ApplyOutcome,
    CommandKind,
    ConflictRecord,
    EntityId,
    EntityState,
    EntityStatus,
    HistoryEvent,
    IntakeCommand,
    Outcome,
    Source,
    SourceClaim,
)
from .quantity import Quantity, Unit, plain_str

Clock = Callable[[], str]


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class ReconciliationLedger:
    """Thread-safe event-sourced reconciliation store."""

    def __init__(
        self,
        journal_path: str | Path | None = None,
        *,
        clock: Clock = utc_now_iso,
        equivalence_rel_tol: Any = None,
    ) -> None:
        self._clock = clock
        self._rel_tol = equivalence_rel_tol
        self._lock = threading.RLock()
        self._states: dict[EntityId, EntityState] = {}
        self._events: list[HistoryEvent] = []
        self._events_by_entity: dict[EntityId, list[HistoryEvent]] = {}
        self._conflicts: dict[str, ConflictRecord] = {}
        self._seen_requests: dict[str, ApplyOutcome] = {}
        self._seq = 0
        self._journal_path = Path(journal_path) if journal_path is not None else None
        self._journal = None
        if self._journal_path is not None:
            self._journal_path.parent.mkdir(parents=True, exist_ok=True)
            self._replay_journal()
            self._journal = self._journal_path.open("a", encoding="utf-8")

    # ------------------------------------------------------------------ setup

    def _replay_journal(self) -> None:
        journal_path = self._journal_path
        if journal_path is None or not journal_path.exists():
            return
        with journal_path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                row = json.loads(line)
                seq = row.get("seq")
                command = IntakeCommand.from_journal(row["command"])
                outcome = self._apply(command, persist=False)
                # Rebuild the request-id idempotency cache so retries after a
                # reopen are still recognized as duplicates.
                self._seen_requests[command.request_id] = outcome
                if seq is not None:
                    self._seq = max(self._seq, int(seq))

    def _append_journal(self, command: IntakeCommand) -> None:
        if self._journal is None:
            return
        self._seq += 1
        row = {"seq": self._seq, "command": command.to_journal()}
        self._journal.write(
            json.dumps(row, ensure_ascii=False, sort_keys=True, default=str) + "\n"
        )
        self._journal.flush()

    def close(self) -> None:
        with self._lock:
            if self._journal is not None:
                self._journal.flush()
                self._journal.close()
                self._journal = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    # -------------------------------------------------------------- public API

    def apply(self, command: IntakeCommand) -> ApplyOutcome:
        """Apply an inbound command, honoring request-id idempotency."""
        with self._lock:
            cached = self._seen_requests.get(command.request_id)
            if cached is not None:
                return ApplyOutcome(
                    outcome=Outcome.DUPLICATE,
                    request_id=command.request_id,
                    entity=command.entity,
                    at=cached.at,
                    canonical_grams=cached.canonical_grams,
                    previous_grams=cached.previous_grams,
                    equivalent=cached.equivalent,
                    conflict=cached.conflict,
                    duplicate=True,
                    message=f"request {command.request_id} already applied; replay ignored",
                )
            outcome = self._apply(command, persist=True)
            self._seen_requests[command.request_id] = outcome
            return outcome

    def get_state(self, entity: EntityId) -> EntityState | None:
        with self._lock:
            return self._states.get(entity)

    def states(
        self,
        *,
        warehouse: str | None = None,
        device: str | None = None,
    ) -> list[EntityState]:
        with self._lock:
            result = list(self._states.values())
        if warehouse is not None:
            result = [state for state in result if state.entity.warehouse == warehouse]
        if device is not None:
            result = [state for state in result if state.entity.device == device]
        return sorted(result, key=lambda state: state.entity.key())

    def history(self, entity: EntityId) -> list[HistoryEvent]:
        with self._lock:
            return list(self._events_by_entity.get(entity, []))

    def all_history(self) -> list[HistoryEvent]:
        with self._lock:
            return list(self._events)

    def get_conflict(self, conflict_id: str) -> ConflictRecord | None:
        with self._lock:
            return self._conflicts.get(conflict_id)

    def conflicts(
        self,
        *,
        warehouse: str | None = None,
        include_resolved: bool = True,
    ) -> list[ConflictRecord]:
        with self._lock:
            result = list(self._conflicts.values())
        if warehouse is not None:
            result = [
                conflict
                for conflict in result
                if conflict.entity.warehouse == warehouse
            ]
        if not include_resolved:
            result = [conflict for conflict in result if conflict.status == "open"]
        return sorted(result, key=lambda conflict: conflict.id)

    def resolve_conflict(
        self,
        conflict_id: str,
        *,
        request_id: str,
        choice: Source | None = None,
        grams: Any = None,
        at: str | None = None,
    ) -> ApplyOutcome:
        """Explicitly resolve a conflict by choosing a source or a gram value.

        The resolution is itself a journaled command, so a reopen preserves it.
        """
        with self._lock:
            conflict = self._conflicts.get(conflict_id)
            if conflict is None:
                raise KeyError(f"unknown conflict {conflict_id}")
            if conflict.status == "resolved":
                raise ValueError(f"conflict {conflict_id} already resolved")
            chosen_grams: Decimal | None
            if grams is not None:
                chosen_grams = Quantity(grams, "g").to_grams()
            else:
                if choice is None:
                    raise ValueError("provide either choice=Source.V1/V2 or grams=")
                match = next(
                    (
                        entry
                        for entry in conflict.entries
                        if entry["source"] == choice.value
                    ),
                    None,
                )
                if match is None:
                    raise ValueError(
                        f"conflict {conflict_id} has no entry from source {choice.value}"
                    )
                chosen_grams = Decimal(match["grams"])
            stamp = at or self._clock()
            command = IntakeCommand(
                request_id=request_id,
                source=choice or Source.V1,
                entity=conflict.entity,
                kind=CommandKind.RESOLVE,
                at=stamp,
                payload={
                    "conflict_id": conflict_id,
                    "choice": choice.value if choice else None,
                    "grams": plain_str(chosen_grams),
                },
                grams=plain_str(chosen_grams),
                conflict_id=conflict_id,
                choice_source=choice,
            )
            outcome = self._apply(command, persist=True)
            self._seen_requests[request_id] = outcome
            return outcome

    # ------------------------------------------------------------- application

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _record_event(
        self,
        entity: EntityId,
        *,
        kind: str,
        request_id: str,
        source: Source | None,
        grams: Decimal | None,
        at: str,
        detail: dict[str, Any] | None = None,
        seq: int | None = None,
    ) -> HistoryEvent:
        event = HistoryEvent(
            seq=seq if seq is not None else self._next_seq(),
            at=at,
            entity=entity,
            kind=kind,
            request_id=request_id,
            source=source,
            grams=plain_str(grams) if grams is not None else None,
            detail=detail or {},
        )
        self._events.append(event)
        self._events_by_entity.setdefault(entity, []).append(event)
        state = self._states.get(entity)
        if state is not None:
            state.history_seqs.append(event.seq)
        return event

    def _apply(self, command: IntakeCommand, *, persist: bool) -> ApplyOutcome:
        if persist:
            self._append_journal(command)
        at = command.at or self._clock()
        entity = command.entity
        state = self._states.get(entity)
        previous_grams = state.canonical_grams if state is not None else None

        if command.kind is CommandKind.NOOP:
            return self._apply_noop(command, state, at, previous_grams)
        if command.kind is CommandKind.REVOKE:
            return self._apply_revoke(command, state, at, previous_grams)
        if command.kind is CommandKind.RESOLVE:
            return self._apply_resolve(command, at, previous_grams)
        return self._apply_measure(command, state, at, previous_grams)

    def _apply_noop(
        self,
        command: IntakeCommand,
        state: EntityState | None,
        at: str,
        previous_grams: Decimal | None,
    ) -> ApplyOutcome:
        # Absent quantity field/sub-object: no measurement opinion.  Even when
        # the entity carries a cleared tombstone, nothing is resurrected.
        self._record_event(
            command.entity,
            kind="noop",
            request_id=command.request_id,
            source=command.source,
            grams=previous_grams,
            at=at,
            detail={"reason": "quantity field or sub-object absent"},
        )
        return ApplyOutcome(
            outcome=Outcome.PRESERVED,
            request_id=command.request_id,
            entity=command.entity,
            at=at,
            canonical_grams=previous_grams,
            previous_grams=previous_grams,
            message="no quantity present in request; existing state preserved",
        )

    def _apply_revoke(
        self,
        command: IntakeCommand,
        state: EntityState | None,
        at: str,
        previous_grams: Decimal | None,
    ) -> ApplyOutcome:
        if state is None:
            state = EntityState(entity=command.entity, created_at=at)
            self._states[command.entity] = state
        state.status = EntityStatus.CLEARED
        state.canonical_grams = None
        state.canonical_source = None
        state.canonical_request_id = None
        state.revoked_at = at
        state.updated_at = at
        state.version += 1
        claim = SourceClaim(
            source=command.source,
            request_id=command.request_id,
            grams=Decimal(0),
            quantity_wire={"revoked": "true"},
            payload=command.payload,
            at=at,
            seq=self._seq + 1,
        )
        state.claims[command.source] = claim
        self._record_event(
            command.entity,
            kind="revoke",
            request_id=command.request_id,
            source=command.source,
            grams=None,
            at=at,
            detail={
                "explicit": True,
                "previous_grams": str(previous_grams)
                if previous_grams is not None
                else None,
            },
        )
        return ApplyOutcome(
            outcome=Outcome.REVOKED,
            request_id=command.request_id,
            entity=command.entity,
            at=at,
            canonical_grams=None,
            previous_grams=previous_grams,
            message="explicit revocation applied; canonical quantity is empty",
        )

    def _apply_measure(
        self,
        command: IntakeCommand,
        state: EntityState | None,
        at: str,
        previous_grams: Decimal | None,
    ) -> ApplyOutcome:
        if command.grams is None or command.quantity is None:
            raise ValueError(
                f"measure command {command.request_id} is missing normalized grams"
            )
        grams = Decimal(command.grams)
        quantity_wire = command.quantity
        if state is None:
            state = EntityState(entity=command.entity, created_at=at)
            self._states[command.entity] = state

        existing_claim = state.claims.get(command.source)
        claim = SourceClaim(
            source=command.source,
            request_id=command.request_id,
            grams=grams,
            quantity_wire=quantity_wire,
            payload=command.payload,
            at=at,
            seq=self._seq + 1,
            claim_count=existing_claim.claim_count + 1 if existing_claim is not None else 1,
        )
        state.claims[command.source] = claim

        if state.status is EntityStatus.CLEARED:
            # A brand-new explicit measurement after a clear repopulates the
            # record; this is driven by the present value in THIS request, not
            # by restoring a historical value.
            state.status = EntityStatus.VALUED
            state.canonical_grams = grams
            state.canonical_source = command.source
            state.canonical_request_id = command.request_id
            state.updated_at = at
            state.version += 1
            self._record_event(
                command.entity,
                kind="measurement",
                request_id=command.request_id,
                source=command.source,
                grams=grams,
                at=at,
                detail={"transition": "cleared->valued", "quantity": quantity_wire},
            )
            return ApplyOutcome(
                outcome=Outcome.REPOPULATED,
                request_id=command.request_id,
                entity=command.entity,
                at=at,
                canonical_grams=grams,
                previous_grams=None,
                message="measurement after explicit clear repopulates the entity",
            )

        if state.status is EntityStatus.ABSENT or state.canonical_grams is None:
            state.status = EntityStatus.VALUED
            state.canonical_grams = grams
            state.canonical_source = command.source
            state.canonical_request_id = command.request_id
            state.updated_at = at
            state.version += 1
            self._record_event(
                command.entity,
                kind="measurement",
                request_id=command.request_id,
                source=command.source,
                grams=grams,
                at=at,
                detail={"quantity": quantity_wire},
            )
            return ApplyOutcome(
                outcome=Outcome.CREATED,
                request_id=command.request_id,
                entity=command.entity,
                at=at,
                canonical_grams=grams,
                message="first committed measurement for entity",
            )

        canonical = state.canonical_grams
        tolerance = self._rel_tol
        equivalent = Quantity(grams, Unit.GRAM).equivalent(
            Quantity(canonical, Unit.GRAM),
            **({"rel_tol": tolerance} if tolerance is not None else {}),
        )
        if equivalent:
            # Equivalent dual write: one physical entry.  Keep the first
            # committed canonical value (unit-normalized grams are equal),
            # refresh provenance, and record a reconciliation event.
            state.updated_at = at
            state.version += 1
            self._record_event(
                command.entity,
                kind="reconciled",
                request_id=command.request_id,
                source=command.source,
                grams=canonical,
                at=at,
                detail={
                    "incoming_grams": str(grams),
                    "canonical_grams": str(canonical),
                    "quantity": quantity_wire,
                    "canonical_source": state.canonical_source.value
                    if state.canonical_source
                    else None,
                },
            )
            return ApplyOutcome(
                outcome=Outcome.RECONCILED,
                request_id=command.request_id,
                entity=command.entity,
                at=at,
                canonical_grams=canonical,
                previous_grams=previous_grams,
                equivalent=True,
                message="equivalent quantity from another/retried source merged into the single entity",
            )

        # Genuine disagreement: surface both sources, do not move canonical.
        conflict = self._build_conflict(command, state, grams, at)
        state.conflict_ids.append(conflict.id)
        state.updated_at = at
        state.version += 1
        self._record_event(
            command.entity,
            kind="conflict",
            request_id=command.request_id,
            source=command.source,
            grams=grams,
            at=at,
            detail={"conflict_id": conflict.id, "entries": conflict.entries},
        )
        return ApplyOutcome(
            outcome=Outcome.CONFLICT,
            request_id=command.request_id,
            entity=command.entity,
            at=at,
            canonical_grams=canonical,
            previous_grams=previous_grams,
            conflict=conflict,
            message=(
                f"quantity disagreement: {command.source.value} claims {grams} g "
                f"but canonical is {canonical} g; conflict {conflict.id} records both sources"
            ),
        )

    def _build_conflict(
        self,
        command: IntakeCommand,
        state: EntityState,
        incoming_grams: Decimal,
        at: str,
    ) -> ConflictRecord:
        incoming = SourceClaim(
            source=command.source,
            request_id=command.request_id,
            grams=incoming_grams,
            quantity_wire=command.quantity or {},
            payload=command.payload,
            at=at,
            seq=self._seq + 1,
        )
        counterpart_source = state.canonical_source or next(
            iter(state.claims), command.source
        )
        counterpart = state.claims.get(counterpart_source)
        if counterpart is None or counterpart.source == command.source:
            others = [
                claim
                for source, claim in state.claims.items()
                if source != command.source
            ]
            counterpart = others[-1] if others else None
        entries: list[dict[str, Any]] = []
        if counterpart is not None:
            entries.append(counterpart.entry())
        entries.append(incoming.entry())
        # Guarantee exactly two distinct source voices when available; if the
        # counterpart claim is from the same source (same-source update), keep
        # the canonical provenance entry as the first voice.
        conflict = ConflictRecord(
            id=f"conflict-{command.request_id}",
            entity=command.entity,
            at=at,
            entries=entries,
        )
        self._conflicts[conflict.id] = conflict
        return conflict

    def _apply_resolve(
        self,
        command: IntakeCommand,
        at: str,
        previous_grams: Decimal | None,
    ) -> ApplyOutcome:
        conflict_id = command.conflict_id or ""
        conflict = self._conflicts.get(conflict_id)
        if conflict is None:
            raise KeyError(f"unknown conflict {conflict_id}")
        grams = Decimal(command.grams or "0")
        state = self._states.get(command.entity)
        if state is None:
            state = EntityState(entity=command.entity, created_at=at)
            self._states[command.entity] = state
        state.status = EntityStatus.VALUED
        state.canonical_grams = grams
        state.canonical_source = command.choice_source or command.source
        state.canonical_request_id = command.request_id
        state.updated_at = at
        state.version += 1
        conflict.status = "resolved"
        conflict.resolution = {
            "request_id": command.request_id,
            "choice": command.choice_source.value if command.choice_source else None,
            "grams": str(grams),
            "at": at,
        }
        self._record_event(
            command.entity,
            kind="resolved",
            request_id=command.request_id,
            source=command.source,
            grams=grams,
            at=at,
            detail={"conflict_id": conflict_id, "resolution": conflict.resolution},
        )
        return ApplyOutcome(
            outcome=Outcome.RESOLVED,
            request_id=command.request_id,
            entity=command.entity,
            at=at,
            canonical_grams=grams,
            previous_grams=previous_grams,
            conflict=conflict,
            message=f"conflict {conflict_id} resolved; canonical set to {grams} g",
        )
