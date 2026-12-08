"""
Migration gateway: dual CloudEvents v0.3/v1 reception with evidence-preserving
time handling, cross-binding replica merge, signed time supplements,
entry withdrawal, and crash-safe outbox recovery.

Consistency model
-----------------
Each ``receive`` persists the complete event, every binding observation and
the time-evidence row plus an outbox entry in ONE SQLite transaction (the
new entry's accept point).  Only after that commit does it propagate the
v0.3 projection to the separate legacy ledger (the old entry) and mark the
outbox row processed.  A crash at ``after_new_accepted`` therefore leaves a
durable, replayable gap; :meth:`recover` closes it idempotently.

Entry modes are persisted, so withdrawing the new version entry and
restarting the process keeps the chosen mode.  Mode switches never rewrite
time evidence and never re-stamp messages with the current clock.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from cloudevents.core.base import BaseCloudEvent
from cloudevents.core.bindings import http as core_http
from cloudevents.core.bindings import kafka as core_kafka
from cloudevents.core.formats.json import JSONFormat
from cloudevents.migration.errors import (
    EntryWithdrawnError,
    EventNotFoundError,
    InjectedCrash,
    SupplementVerificationError,
)
from cloudevents.migration.legacy import LegacyEntryLedger, LegacyProjection
from cloudevents.migration.signing import IssuerRegistry, TimeSupplement
from cloudevents.migration.store import MigrationStore, ReadMeter
from cloudevents.migration.time_evidence import (
    CRASH_AFTER_NEW_ACCEPTED,
    KIND_ORIGINAL,
    KIND_SUPPLEMENT,
    STATUS_PENDING,
    STATUS_PROVEN,
    STATUS_SUPPLEMENTED,
    TimeFact,
    aggregate_time_fact,
    business_date_for,
    parse_time_token,
    utc_now_iso,
)
from cloudevents.migration.wire import (
    WireMessage,
    decode_preserving,
    extract_time_token,
    from_core_http,
    from_core_kafka,
    from_public_http,
    from_public_kafka,
    project_v03_json,
)

ENTRY_DUAL = "dual"
ENTRY_LEGACY_V03 = "legacy-v03"
ENTRY_V1_ONLY = "v1-only"


class EntryMode:
    """Supported entry modes (string constants for easy persistence)."""

    DUAL = ENTRY_DUAL
    LEGACY_V03 = ENTRY_LEGACY_V03
    V1_ONLY = ENTRY_V1_ONLY
    ALL = (ENTRY_DUAL, ENTRY_LEGACY_V03, ENTRY_V1_ONLY)


OUTCOME_ACCEPTED = "accepted"
OUTCOME_REPLICA = "replica-merged"
OUTCOME_DUPLICATE = "duplicate-delivery"
OUTCOME_SUPPLEMENTED = "time-supplemented"


@dataclass(frozen=True)
class EventIdentity:
    """CloudEvents identity is the ``(source, id)`` pair."""

    source: str
    event_id: str

    @property
    def key(self) -> str:
        return f"{self.source}#{self.event_id}"


@dataclass
class IngestResult:
    outcome: str
    event_key: str
    source: str
    event_id: str
    specversion: str
    mode: str
    duplicate: bool = False
    legacy_applied: bool = False
    outbox_seq: int | None = None
    observation_id: int | None = None
    fact: TimeFact | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SupplementResult:
    event_key: str
    verified: bool
    supplement: dict[str, Any]
    fact: TimeFact


@dataclass
class RecoveryReport:
    scanned: int = 0
    applied: int = 0
    duplicate: int = 0
    failed: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "applied": self.applied,
            "duplicate": self.duplicate,
            "failed": self.failed,
            "errors": self.errors,
        }


@dataclass
class ModeChange:
    mode: str
    reason: str | None
    recovery: RecoveryReport | None = None
    pending_outbox: int = 0


@dataclass
class BindingRead:
    binding: str
    mode: str
    fingerprint: str
    raw_time: str | None
    offset_minutes: int | None
    source: str
    event_id: str
    event: Any = None


@dataclass
class ReadBackView:
    identity: EventIdentity
    fact: TimeFact
    reads: list[BindingRead]


class CrashHook:
    """
    Fault injection at named pipeline points.

    ``action="raise"`` raises :class:`InjectedCrash` (in-process restart
    tests); ``action="exit"`` calls ``os._exit(7)`` after writing a marker,
    giving a real process-death window for subprocess drills.
    """

    def __init__(
        self,
        points: Iterable[str] = (CRASH_AFTER_NEW_ACCEPTED,),
        *,
        action: str = "raise",
        trigger_counts: dict[str, int] | None = None,
        marker_path: str | None = None,
    ) -> None:
        self.points = set(points)
        self.action = action
        self.trigger_counts = dict(trigger_counts or {})
        self.marker_path = marker_path
        self._hits: dict[str, int] = {point: 0 for point in self.points}
        self._lock = threading.Lock()

    def hit(self, point: str, **context: Any) -> None:
        if point not in self.points:
            return
        with self._lock:
            self._hits[point] += 1
            hits = self._hits[point]
        trigger = self.trigger_counts.get(point, 1)
        if hits < trigger:
            return
        if self.marker_path:
            marker = {
                "point": point,
                "hits": hits,
                "trigger": trigger,
                "context": {
                    key: value
                    for key, value in context.items()
                    if isinstance(value, (str, int, float, bool, type(None)))
                },
            }
            with open(self.marker_path, "w", encoding="utf-8") as handle:
                json.dump(marker, handle)
                handle.flush()
                os.fsync(handle.fileno())
        if self.action == "exit":
            os._exit(7)
        raise InjectedCrash(point, context)


class MigrationGateway:
    """Dual-reception migration gateway with evidence ledger and replay."""

    def __init__(
        self,
        store_path: str = ":memory:",
        *,
        legacy: LegacyEntryLedger | None = None,
        registry: IssuerRegistry | None = None,
        mode: str = EntryMode.DUAL,
        crash: CrashHook | None = None,
        meter: ReadMeter | None = None,
        business_timezone: str | None = None,
    ) -> None:
        self.store = MigrationStore(store_path, meter=meter)
        self.legacy = legacy or LegacyEntryLedger(":memory:")
        self.registry = registry or IssuerRegistry()
        self.crash = crash
        self.business_timezone = business_timezone
        self._closed = False

        existing_mode = self.store.get_mode_row()
        if existing_mode is None:
            self.store.set_mode(mode, "initialized", seq=0)

    # ------------------------------------------------------------------
    # Construction / lifecycle
    # ------------------------------------------------------------------

    @classmethod
    def open(cls, path: str, **kwargs: Any) -> "MigrationGateway":
        return cls(store_path=path, **kwargs)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.store.close()
        self.legacy.close()

    def __enter__(self) -> "MigrationGateway":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    @property
    def mode(self) -> str:
        return self.store.get_mode(default=EntryMode.DUAL)

    # ------------------------------------------------------------------
    # Mode management (dual receive / withdraw / restore)
    # ------------------------------------------------------------------

    def set_mode(self, mode: str, reason: str | None = None) -> ModeChange:
        if mode not in EntryMode.ALL:
            raise ValueError(
                f"Unknown entry mode {mode!r}; expected one of {EntryMode.ALL}"
            )
        self.store.set_mode(mode, reason)
        return ModeChange(
            mode=mode, reason=reason, pending_outbox=self.store.count_outbox("PENDING")
        )

    def withdraw_new_entry(
        self, reason: str = "new v1 entry withdrawn", *, drain: bool = True
    ) -> ModeChange:
        """
        Withdraw the new-version entry and switch to the legacy v0.3 entry.

        ``drain`` replays the durable outbox so every message already
        accepted by the new entry reaches the old ledger before the mode
        flips.  Mode switching never alters stored time evidence.
        """
        recovery = self.recover() if drain else None
        self.store.set_mode(EntryMode.LEGACY_V03, reason)
        return ModeChange(
            mode=EntryMode.LEGACY_V03,
            reason=reason,
            recovery=recovery,
            pending_outbox=self.store.count_outbox("PENDING"),
        )

    def restore_new_entry(self, reason: str = "new v1 entry restored") -> ModeChange:
        return self.set_mode(EntryMode.DUAL, reason)

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------

    def receive(self, wire: WireMessage) -> IngestResult:
        """
        Accept one neutral wire message through the active entry mode.

        Returns an :class:`IngestResult`; exact delivery redelivery yields
        ``duplicate-delivery`` without creating new evidence.  The method is
        thread-safe (the store serializes write transactions).
        """
        if not isinstance(wire, WireMessage):
            raise TypeError(
                "receive() expects a WireMessage; use receive_http/receive_kafka adapters"
            )

        active_mode = self.mode
        wire_time = extract_time_token(wire)
        fingerprint = wire.fingerprint()

        existing_delivery = self.store.find_delivery(fingerprint)
        if existing_delivery is not None:
            fact = self.get_time_fact(str(existing_delivery["event_key"]))
            return IngestResult(
                outcome=OUTCOME_DUPLICATE,
                event_key=str(existing_delivery["event_key"]),
                source=fact.source if fact else "",
                event_id=fact.event_id if fact else "",
                specversion=fact.specversion if fact else "",
                mode=active_mode,
                duplicate=True,
                legacy_applied=True,
                observation_id=int(existing_delivery["obs_id"]),
                fact=fact,
                detail={"fingerprint": fingerprint},
            )

        event, preserved_time = decode_preserving(wire)
        identity = EventIdentity(str(event.get_source()), str(event.get_id()))
        event_key = identity.key
        specversion = str(event.get_specversion())

        if active_mode == EntryMode.LEGACY_V03 and specversion != "0.3":
            raise EntryWithdrawnError(specversion, active_mode)
        if active_mode == EntryMode.V1_ONLY and specversion == "0.3":
            raise EntryWithdrawnError(specversion, active_mode)

        canonical_json = self._canonical_for_storage(event)
        projection_json = project_v03_json(event, preserved_time)
        projection = LegacyProjection(
            event_key=event_key,
            source=identity.source,
            event_id=identity.event_id,
            specversion="0.3",
            wire_json=projection_json,
            binding=wire.binding,
            fingerprint=fingerprint,
        )
        now = utc_now_iso()

        try:
            with self.store.transaction():
                event_row = self.store.get_event(event_key)
                is_new_event = event_row is None

                # The outbox autoincrement is the globally monotonic delivery
                # sequence; reusing it avoids an O(N) MAX() scan per write.
                outbox_seq = self.store.insert_outbox(
                    event_key=event_key,
                    payload_json=projection.to_json(),
                    binding=wire.binding,
                    delivery_fp=fingerprint,
                    now=now,
                )

                if event_row is None:
                    delivery_seq = outbox_seq
                    initial_status = (
                        STATUS_PENDING if not preserved_time.has_time else STATUS_PROVEN
                    )
                    initial_date = business_date_for(
                        preserved_time.instant_utc,
                        preserved_time.offset_minutes,
                        self.business_timezone,
                    )
                    self.store.insert_event(
                        event_key=event_key,
                        source=identity.source,
                        event_id=identity.event_id,
                        specversion=specversion,
                        event_type=str(event.get_type()),
                        canonical_json=canonical_json,
                        time_status=initial_status,
                        business_date=initial_date,
                        seq=delivery_seq,
                        now=now,
                    )
                else:
                    delivery_seq = int(event_row["first_seq"])
                    current_status = str(event_row["time_status"])
                    if preserved_time.has_time and current_status == STATUS_PENDING:
                        upgraded_date = business_date_for(
                            preserved_time.instant_utc,
                            preserved_time.offset_minutes,
                            self.business_timezone,
                        )
                        self.store.update_event_time(
                            event_key, STATUS_PROVEN, upgraded_date, now
                        )
                    elif preserved_time.has_time and not event_row["business_date"]:
                        upgraded_date = business_date_for(
                            preserved_time.instant_utc,
                            preserved_time.offset_minutes,
                            self.business_timezone,
                        )
                        self.store.update_event_time(
                            event_key, current_status, upgraded_date, now
                        )

                observation_id = self.store.insert_observation(
                    event_key=event_key,
                    binding=wire.binding,
                    mode=wire.mode or "structured",
                    headers_json=json.dumps(
                        wire.normalized_headers(), ensure_ascii=False, sort_keys=True
                    ),
                    body=wire.body,
                    raw_time=preserved_time.raw,
                    offset_minutes=preserved_time.offset_minutes,
                    wire_instant=preserved_time.instant_utc.isoformat()
                    if preserved_time.instant_utc
                    else None,
                    fingerprint=fingerprint,
                    delivery_seq=delivery_seq,
                    received_at=now,
                )

                revision = self.store.next_evidence_revision(event_key)
                evidence_status = (
                    STATUS_PENDING if not preserved_time.has_time else STATUS_PROVEN
                )
                evidence_date = business_date_for(
                    preserved_time.instant_utc,
                    preserved_time.offset_minutes,
                    self.business_timezone,
                )
                self.store.insert_evidence(
                    event_key=event_key,
                    revision=revision,
                    kind=KIND_ORIGINAL,
                    status=evidence_status,
                    raw_time=preserved_time.raw,
                    instant_utc=preserved_time.instant_utc.isoformat()
                    if preserved_time.instant_utc
                    else None,
                    offset_minutes=preserved_time.offset_minutes,
                    business_date=evidence_date,
                    binding=wire.binding,
                    seq=delivery_seq,
                    created_at=now,
                )
        except sqlite3.IntegrityError as exc:
            if "fingerprint" not in str(exc):
                raise
            existing = self.store.find_delivery(fingerprint)
            if existing is None:
                raise
            fact = self.get_time_fact(str(existing["event_key"]))
            return IngestResult(
                outcome=OUTCOME_DUPLICATE,
                event_key=str(existing["event_key"]),
                source=fact.source if fact else "",
                event_id=fact.event_id if fact else "",
                specversion=fact.specversion if fact else "",
                mode=active_mode,
                duplicate=True,
                observation_id=int(existing["obs_id"]),
                fact=fact,
                detail={"fingerprint": fingerprint, "race": True},
            )

        # The new entry has durably accepted the message.  This is the
        # crash window before the legacy entry observes the result.
        if self.crash is not None:
            self.crash.hit(
                CRASH_AFTER_NEW_ACCEPTED,
                event_key=event_key,
                outbox_seq=outbox_seq,
                binding=wire.binding,
            )

        legacy_applied = self._dispatch_projection(projection, outbox_seq)
        fact = self.get_time_fact(event_key)
        outcome = OUTCOME_ACCEPTED if is_new_event else OUTCOME_REPLICA
        return IngestResult(
            outcome=outcome,
            event_key=event_key,
            source=identity.source,
            event_id=identity.event_id,
            specversion=specversion,
            mode=active_mode,
            legacy_applied=legacy_applied,
            outbox_seq=outbox_seq,
            observation_id=observation_id,
            fact=fact,
            detail={
                "fingerprint": fingerprint,
                "wire_time": preserved_time.raw,
                "offset_minutes": preserved_time.offset_minutes,
            },
        )

    def receive_many(
        self,
        wires: Iterable[WireMessage],
        *,
        workers: int = 1,
        on_result: Callable[[int, IngestResult], None] | None = None,
    ) -> list[IngestResult]:
        """
        Ingest a mixed batch, optionally from a thread pool.

        Results are returned in input order.  With ``workers > 1`` the batch
        exercises concurrent reception against the serialized store.
        """
        wire_list = list(wires)
        results: list[IngestResult] = []
        if workers and workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(self.receive, wire) for wire in wire_list]
                for index, future in enumerate(futures):
                    result = future.result()
                    results.append(result)
                    if on_result is not None:
                        on_result(index, result)
        else:
            for index, wire in enumerate(wire_list):
                result = self.receive(wire)
                results.append(result)
                if on_result is not None:
                    on_result(index, result)
        return results

    # -- binding-specific convenience entry points -----------------------

    def receive_http(self, message: core_http.HTTPMessage) -> IngestResult:
        return self.receive(from_core_http(message))

    def receive_kafka(self, message: core_kafka.KafkaMessage) -> IngestResult:
        return self.receive(from_core_kafka(message))

    def receive_public_http(
        self, headers: dict[str, str], data: str | bytes | None
    ) -> IngestResult:
        return self.receive(from_public_http(headers, data))

    def receive_public_kafka(self, message: Any) -> IngestResult:
        return self.receive(from_public_kafka(message))

    # ------------------------------------------------------------------
    # Legacy propagation / recovery
    # ------------------------------------------------------------------

    def _dispatch_projection(
        self, projection: LegacyProjection, outbox_seq: int
    ) -> bool:
        try:
            outcome = self.legacy.apply(projection)
            self.store.mark_outbox(outbox_seq, "PROCESSED")
            return True
        except Exception as exc:  # sink failure must leave a replayable gap
            self.store.mark_outbox(outbox_seq, "PENDING", str(exc))
            return False

    def recover(self) -> RecoveryReport:
        """
        Replay every durable outbox entry not yet acknowledged by the old
        entry.  Legacy application is idempotent, so re-running recovery
        after a crash between apply and checkpoint is safe.
        """
        report = RecoveryReport()
        rows = self.store.list_pending_outbox(limit=1000000)
        report.scanned = len(rows)
        for row in rows:
            seq = int(row["seq"])
            if str(row["kind"]) != "event":
                self.store.mark_outbox(seq, "PROCESSED")
                continue
            try:
                projection = LegacyProjection.from_json(str(row["payload_json"]))
                outcome = self.legacy.apply(projection)
                self.store.mark_outbox(seq, "PROCESSED")
                if outcome == "applied":
                    report.applied += 1
                else:
                    report.duplicate += 1
            except Exception as exc:
                report.failed += 1
                report.errors.append({"seq": seq, "error": str(exc)})
                self.store.mark_outbox(seq, "PENDING", str(exc))
        return report

    # ------------------------------------------------------------------
    # Signed time supplements
    # ------------------------------------------------------------------

    def submit_supplement(
        self,
        supplement: TimeSupplement,
        *,
        verify: bool = True,
    ) -> SupplementResult:
        """
        Attach a credentialed late business time to an existing identity.

        A valid supplement appends an evidence revision and moves the fact to
        ``supplemented`` with the resolved business date.  It is never
        treated as a duplicate event delivery: supplements live on the
        separate evidence timeline keyed by ``(source, id)``.
        """
        identity = EventIdentity(supplement.event_source, supplement.event_id)
        event_row = self.store.get_event(identity.key)
        if event_row is None:
            raise EventNotFoundError(
                f"Cannot supplement unknown identity {identity.source!r}#{identity.event_id!r}"
            )

        if verify:
            try:
                self.registry.verify(supplement)
            except SupplementVerificationError:
                self.store.add_audit(
                    "supplement_rejected",
                    {
                        "event_key": identity.key,
                        "issuer": supplement.issuer,
                        "key_id": supplement.key_id,
                        "reason": "verification_failed",
                    },
                )
                raise

        claimed = parse_time_token(supplement.time)
        business_date = supplement.business_date or business_date_for(
            claimed.instant_utc,
            claimed.offset_minutes,
            self.business_timezone,
        )
        now = utc_now_iso()
        verified = bool(verify and supplement.signature)

        with self.store.transaction():
            revision = self.store.next_evidence_revision(identity.key)
            self.store.insert_evidence(
                event_key=identity.key,
                revision=revision,
                kind=KIND_SUPPLEMENT,
                status=STATUS_SUPPLEMENTED if verified else STATUS_PENDING,
                raw_time=supplement.time,
                instant_utc=claimed.instant_utc.isoformat()
                if claimed.instant_utc
                else None,
                offset_minutes=claimed.offset_minutes,
                business_date=business_date,
                binding=None,
                seq=int(event_row["first_seq"]),
                issuer=supplement.issuer,
                key_id=supplement.key_id,
                signature=supplement.signature or None,
                verified=verified,
                supplement_json=supplement.to_wire().decode("utf-8"),
                created_at=now,
            )
            if verified:
                self.store.update_event_time(
                    identity.key, STATUS_SUPPLEMENTED, business_date, now
                )

        self.store.add_audit(
            "time_supplement",
            {
                "event_key": identity.key,
                "revision": revision,
                "issuer": supplement.issuer,
                "verified": verified,
                "business_date": business_date,
            },
        )
        fact = self.get_time_fact(identity.key)
        return SupplementResult(
            event_key=identity.key,
            verified=verified,
            supplement=supplement.to_dict(),
            fact=fact,
        )

    def sign_and_submit(
        self,
        issuer_key: Any,
        source: str,
        event_id: str,
        time: str,
        *,
        business_date: str | None = None,
        note: str | None = None,
    ) -> SupplementResult:
        """Sign a supplement with a registered :class:`IssuerKey` and apply it."""
        from cloudevents.migration.signing import issue_supplement

        supplement = issue_supplement(
            issuer_key,
            source,
            event_id,
            time,
            business_date=business_date,
            note=note,
        )
        return self.submit_supplement(supplement)

    # ------------------------------------------------------------------
    # Historical reads / review
    # ------------------------------------------------------------------

    def get_time_fact(self, event_key: str) -> TimeFact:
        event_row = self.store.get_event(event_key)
        if event_row is None:
            raise EventNotFoundError(f"Unknown event key {event_key!r}")
        evidence_rows = self.store.list_evidence(event_key)
        observation_rows = self.store.list_observation_meta(event_key)
        return aggregate_time_fact(
            event_row,
            evidence_rows,
            observation_rows,
            self.business_timezone,
        )

    def get_time_facts(self) -> list[TimeFact]:
        """Full historical review read: one aggregated fact per identity."""
        event_rows = self.store.list_events()
        evidence_by_key: dict[str, list[Any]] = {}
        for row in self.store.list_all_evidence():
            evidence_by_key.setdefault(str(row["event_key"]), []).append(row)
        observations_by_key: dict[str, list[Any]] = {}
        for row in self.store.list_all_observation_meta():
            observations_by_key.setdefault(str(row["event_key"]), []).append(row)
        return [
            aggregate_time_fact(
                event_row,
                evidence_by_key.get(str(event_row["event_key"]), []),
                observations_by_key.get(str(event_row["event_key"]), []),
                self.business_timezone,
            )
            for event_row in event_rows
        ]

    def get_event(self, event_key: str) -> BaseCloudEvent:
        """
        Reconstruct the complete SDK event from the first raw observation,
        preserving the original version and time evidence semantics.
        """
        observations = self.store.list_observations(event_key)
        if not observations:
            raise EventNotFoundError(f"No observations for {event_key!r}")
        first = observations[0]
        headers = json.loads(str(first["headers_json"]))
        wire = WireMessage(
            binding=str(first["binding"]),
            headers=headers,
            body=bytes(first["body"]),
            mode=str(first["mode"]),
        )
        event, _ = decode_preserving(wire)
        return event

    def read_back(self, source: str, event_id: str) -> ReadBackView:
        """
        Read one identity back through every actual binding replica stored
        for it, returning the time fact plus per-binding decoded reads.
        """
        identity = EventIdentity(source, event_id)
        fact = self.get_time_fact(identity.key)
        reads: list[BindingRead] = []
        for row in self.store.list_observations(identity.key):
            headers = json.loads(str(row["headers_json"]))
            wire = WireMessage(
                binding=str(row["binding"]),
                headers=headers,
                body=bytes(row["body"]),
                mode=str(row["mode"]),
            )
            event, wire_time = decode_preserving(wire)
            reads.append(
                BindingRead(
                    binding=str(row["binding"]),
                    mode=str(row["mode"]),
                    fingerprint=str(row["fingerprint"]),
                    raw_time=wire_time.raw,
                    offset_minutes=wire_time.offset_minutes,
                    source=str(event.get_source()),
                    event_id=str(event.get_id()),
                    event=event,
                )
            )
        return ReadBackView(identity=identity, fact=fact, reads=reads)

    def snapshot(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "counts": self.store.counts(),
            "legacy_count": self.legacy.count(),
            "rows": self.store.snapshot_rows(),
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _canonical_for_storage(self, event: BaseCloudEvent) -> str:
        return JSONFormat().write(event).decode("utf-8")
