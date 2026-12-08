"""Intake pipeline: per-channel isolated workers and evidence adjudication."""

from __future__ import annotations

import queue
import threading
import time
from datetime import datetime
from typing import Any

from cloudevents.core.bindings import amqp as amqp_binding
from cloudevents.core.bindings import http as http_binding
from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v1.event import CloudEvent
from siteintake.authority_service import ReceiptProvider
from siteintake.clock import Clock, SystemClock, parse_instant
from siteintake.model import (
    Decision,
    EvidenceRecord,
    ProcessOutcome,
    QuarantineEntry,
    RejectReason,
    WireItem,
)
from siteintake.receipts import ReceiptAuthority, ReceiptJournal
from siteintake.store import DeliveryStore

MARKER_HEADER_NAMES = ("x-transport-site", "transport-site", "site")
MARKER_PROP_NAMES = ("transport_site", "x_transport_site", "site")


def extract_transport_site(channel: str, markers: dict[str, str]) -> str | None:
    """Read the actual transport-site marker from channel metadata.

    The marker lives outside the CloudEvents envelope namespace: an HTTP
    header or an unprefixed AMQP application property.  The plain ``site``
    name is accepted too so the same-name collision can be exercised.
    """

    for canonical in (
        "transport_site",
        "transport-site",
        "x-transport-site",
        "x_transport_site",
    ):
        if markers.get(canonical):
            return str(markers[canonical])
    if channel == "http":
        for name in MARKER_HEADER_NAMES:
            for key, value in markers.items():
                if key.lower() == name and value:
                    return str(value)
    else:
        for name in MARKER_PROP_NAMES:
            if markers.get(name):
                return str(markers[name])
    return None


class IntakeSystem:
    """Two-channel intake with one isolated worker queue per channel."""

    def __init__(
        self,
        provider: ReceiptProvider,
        authority: ReceiptAuthority,
        *,
        store: DeliveryStore | None = None,
        clock: Clock | None = None,
        journal_dir: str | None = None,
        enable_journals: bool = True,
    ) -> None:
        self.provider = provider
        self.authority = authority
        self.store = store or DeliveryStore()
        self.clock = clock or SystemClock()
        self._format = JSONFormat()
        self._queues: dict[str, queue.Queue[WireItem | None]] = {
            "http": queue.Queue(),
            "amqp": queue.Queue(),
        }
        self._gates: dict[str, threading.Event] = {
            "http": threading.Event(),
            "amqp": threading.Event(),
        }
        self._gates["http"].set()
        self._gates["amqp"].set()
        self._threads: dict[str, threading.Thread] = {}
        self._stop = threading.Event()
        self.latency_ms: dict[str, list[float]] = {"http": [], "amqp": []}
        self.service_latency_ms: dict[str, list[float]] = {"http": [], "amqp": []}
        self.processed_counts: dict[str, int] = {"http": 0, "amqp": 0}
        self.duplicate_counts: dict[str, int] = {"http": 0, "amqp": 0}
        self._stats_lock = threading.Lock()
        self.journals: dict[str, ReceiptJournal] = {}
        self._journaled: dict[str, set[str]] = {"http": set(), "amqp": set()}
        if enable_journals:
            if journal_dir is None:
                import tempfile

                journal_dir = tempfile.mkdtemp(prefix="siteintake-journals-")
            from pathlib import Path

            directory = Path(journal_dir)
            directory.mkdir(parents=True, exist_ok=True)
            for channel in ("http", "amqp"):
                self.journals[channel] = ReceiptJournal(
                    directory / f"receipts-{channel}.jsonl"
                )
        for channel in ("http", "amqp"):
            thread = threading.Thread(
                target=self._worker_loop,
                args=(channel,),
                name=f"siteintake-worker-{channel}",
                daemon=True,
            )
            thread.start()
            self._threads[channel] = thread

    # ------------------------------------------------------------------ life
    def pause_channel(self, channel: str) -> None:
        self._gates[channel].clear()

    def resume_channel(self, channel: str) -> None:
        self._gates[channel].set()

    def wait_drained(self, channel: str, timeout: float = 60.0) -> bool:
        """Wait until every queued item for ``channel`` has been processed."""

        queue_ref = self._queues[channel]
        deadline = time.monotonic() + timeout
        while queue_ref.unfinished_tasks > 0:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.005)
        return True

    def wait_evidence(
        self, evidence_id: str, timeout: float = 15.0
    ) -> EvidenceRecord | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            evidence = self.store.get_evidence(evidence_id)
            if evidence is not None:
                return evidence
            time.sleep(0.01)
        return self.store.get_evidence(evidence_id)

    def wait_quarantine_count(
        self, count: int, timeout: float = 15.0
    ) -> list[QuarantineEntry]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            entries = self.store.quarantine()
            if len(entries) >= count:
                return entries
            time.sleep(0.01)
        return self.store.quarantine()

    def shutdown(self, timeout: float = 10.0) -> None:
        self._stop.set()
        for channel, queue_ref in self._queues.items():
            queue_ref.put(None)
            self._gates[channel].set()
        for thread in self._threads.values():
            thread.join(timeout=timeout)

    def __enter__(self) -> "IntakeSystem":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.shutdown()

    # -------------------------------------------------------------- ingestion
    def submit(
        self,
        channel: str,
        dto: Any,
        markers: dict[str, str],
        *,
        received_at: datetime | None = None,
    ) -> WireItem:
        item = WireItem(
            channel=channel,
            dto=dto,
            markers=dict(markers),
            enqueued_perf=time.perf_counter(),
            received_at=received_at,
        )
        self._queues[channel].put(item)
        return item

    def queue_depth(self, channel: str) -> int:
        return self._queues[channel].qsize()

    def _worker_loop(self, channel: str) -> None:
        queue_ref = self._queues[channel]
        while True:
            item = queue_ref.get()
            try:
                if item is None:
                    return
                self._gates[channel].wait()
                started = time.perf_counter()
                outcome = self.process_wire(item)
                service_ms = (time.perf_counter() - started) * 1000.0
                outcome.latency_ms = service_ms
                intake_ms = (time.perf_counter() - item.enqueued_perf) * 1000.0
                self.latency_ms[channel].append(intake_ms)
                self.service_latency_ms[channel].append(service_ms)
                with self._stats_lock:
                    self.processed_counts[channel] += 1
                    if outcome.decision == Decision.DUPLICATE:
                        self.duplicate_counts[channel] += 1
            except Exception as exc:  # noqa: BLE001 - worker must survive bad item
                self.store.add_quarantine(
                    QuarantineEntry(
                        evidence_id=f"{channel}:<unparseable>",
                        channel=channel,
                        ce_id=None,
                        reason=RejectReason.MALFORMED_MESSAGE.value,
                        detail=f"{type(exc).__name__}: {exc}",
                        received_at=self.clock.now().isoformat(),
                    )
                )
            finally:
                queue_ref.task_done()

    def process_wire(self, item: WireItem) -> ProcessOutcome:
        try:
            if item.channel == "http":
                event = http_binding.from_http(item.dto, self._format, CloudEvent)
            elif item.channel == "amqp":
                event = amqp_binding.from_amqp(item.dto, self._format, CloudEvent)
            else:
                raise ValueError(f"unknown channel: {item.channel}")
        except Exception as exc:  # noqa: BLE001
            ce_id = None
            self._quarantine(
                channel=item.channel,
                ce_id=None,
                reason=RejectReason.MALFORMED_MESSAGE,
                detail=f"binding decode failed: {type(exc).__name__}: {exc}",
                markers=item.markers,
            )
            return ProcessOutcome(
                decision=Decision.REJECTED,
                evidence_id=f"{item.channel}:<decode-failed>",
                reason=RejectReason.MALFORMED_MESSAGE.value,
                detail=str(exc),
            )
        return self.process_event(item.channel, event, item.markers)

    # ------------------------------------------------------------- adjudication
    def process_event(
        self,
        channel: str,
        event: CloudEvent,
        markers: dict[str, str],
    ) -> ProcessOutcome:
        attributes = event.get_attributes()
        data = event.get_data()
        if not isinstance(data, dict):
            data = {}

        ce_id = attributes.get("id")
        if not ce_id:
            return self._reject(
                channel,
                None,
                RejectReason.MALFORMED_MESSAGE,
                "CloudEvent missing required id",
                markers,
                data,
            )
        evidence_id = f"{channel}:{ce_id}"

        if self.store.has_evidence(evidence_id):
            existing = self.store.get_evidence(evidence_id)
            case_key = self.store.case_for_evidence(evidence_id)
            with self._stats_lock:
                self.duplicate_counts[channel] += 1
            return ProcessOutcome(
                decision=Decision.DUPLICATE,
                evidence_id=evidence_id,
                case_key=case_key,
                detail="identical channel+CloudEvent id already committed",
            )

        ce_source = attributes.get("source")
        declared_site = self._site_from_source(ce_source)
        ce_time = attributes.get("time")
        transport_site = extract_transport_site(channel, markers)
        payload_site = data.get("site")
        business_source = data.get("business_source")
        issued_raw = data.get("issued_at")
        if issued_raw is None and isinstance(ce_time, datetime):
            issued_raw = ce_time.isoformat()
        elif issued_raw is None and ce_time is not None:
            issued_raw = str(ce_time)

        try:
            issued_at = parse_instant(issued_raw)
        except (ValueError, TypeError) as exc:
            return self._reject(
                channel,
                ce_id,
                RejectReason.MALFORMED_MESSAGE,
                f"unparseable issuance time {issued_raw!r}: {exc}",
                markers,
                data,
            )

        if not business_source:
            return self._reject(
                channel,
                ce_id,
                RejectReason.MISSING_BUSINESS_SOURCE,
                "event data has no business_source",
                markers,
                data,
                evidence_id=evidence_id,
            )
        if issued_at is None:
            return self._reject(
                channel,
                ce_id,
                RejectReason.MISSING_ISSUED_AT,
                "event has no issuance timestamp",
                markers,
                data,
                evidence_id=evidence_id,
            )

        authz = self.provider.find_authorization(
            str(business_source), issued_at.isoformat(), channel
        )
        if authz is None:
            return self._reject(
                channel,
                ce_id,
                RejectReason.WINDOW_MISMATCH,
                f"no authorization for {business_source!r} covering issuance "
                f"{issued_at.isoformat()} on channel {channel}",
                markers,
                data,
                evidence_id=evidence_id,
            )
        if not self.authority.verify(authz):
            return self._reject(
                channel,
                ce_id,
                RejectReason.BAD_SIGNATURE,
                f"authorization receipt {authz.get('id')} failed signature verification",
                markers,
                data,
                evidence_id=evidence_id,
            )
        valid_from = parse_instant(authz.get("valid_from"))
        valid_until = parse_instant(authz.get("valid_until"))
        if (
            valid_from is None
            or valid_until is None
            or not (valid_from <= issued_at < valid_until)
        ):
            return self._reject(
                channel,
                ce_id,
                RejectReason.WINDOW_MISMATCH,
                f"authorization {authz.get('id')} window "
                f"[{authz.get('valid_from')}, {authz.get('valid_until')}) does not cover "
                f"issuance {issued_at.isoformat()}",
                markers,
                data,
                evidence_id=evidence_id,
            )
        allowed_channels = authz.get("channels")
        if allowed_channels and channel not in allowed_channels:
            return self._reject(
                channel,
                ce_id,
                RejectReason.CHANNEL_NOT_AUTHORIZED,
                f"authorization {authz.get('id')} only allows {allowed_channels}",
                markers,
                data,
                evidence_id=evidence_id,
            )

        self._journal_receipt(channel, authz)
        timestamp = self.clock.now().isoformat()
        canonical_site = str(authz["site"])
        conflict = bool(
            transport_site and canonical_site and transport_site != canonical_site
        )
        display_conflict = bool(
            canonical_site
            and (
                (declared_site is not None and declared_site != canonical_site)
                or (payload_site is not None and payload_site != canonical_site)
            )
        )

        evidence = EvidenceRecord(
            evidence_id=evidence_id,
            channel=channel,
            ce_id=str(ce_id),
            ce_source=str(ce_source) if ce_source is not None else None,
            declared_site=declared_site,
            payload_site=str(payload_site) if payload_site is not None else None,
            transport_site=transport_site,
            canonical_site=canonical_site,
            business_source=str(business_source),
            fact_id=str(data["fact_id"]) if data.get("fact_id") is not None else None,
            metric=str(data["metric"]) if data.get("metric") is not None else None,
            qty=float(data["qty"]) if data.get("qty") is not None else None,
            issued_at=issued_at.isoformat(),
            event_time=ce_time.isoformat()
            if isinstance(ce_time, datetime)
            else str(ce_time)
            if ce_time
            else None,
            authz_receipt_id=str(authz["id"]),
            authz_valid_from=str(authz["valid_from"]),
            authz_valid_until=str(authz["valid_until"]),
            provenance_conflict=conflict,
            display_conflict=display_conflict,
            markers={key: str(value) for key, value in markers.items()},
            raw_data=dict(data),
            received_at=timestamp,
        )

        equivalence = self._fetch_named_receipt(
            channel,
            data.get("equivalence_receipt"),
            expected_kind="equivalence",
            ce_id=ce_id,
            markers=markers,
            data=data,
            evidence_id=evidence_id,
        )
        if equivalence is not None and not isinstance(equivalence, ProcessOutcome):
            outcome = self._apply_equivalence(
                channel, evidence, equivalence, data, timestamp
            )
            if outcome is not None:
                return outcome
            return self._reject(
                channel,
                ce_id,
                RejectReason.EQUIVALENCE_NOT_CONFIRMED,
                "equivalence receipt could not be applied",
                markers,
                data,
                evidence_id=evidence_id,
            )
        if isinstance(equivalence, ProcessOutcome):
            return equivalence

        correction = self._fetch_named_receipt(
            channel,
            data.get("correction_receipt"),
            expected_kind="correction",
            ce_id=ce_id,
            markers=markers,
            data=data,
            evidence_id=evidence_id,
        )
        if isinstance(correction, ProcessOutcome):
            return correction
        if correction is not None:
            target_key = correction.get("target_case_key")
            if not target_key or self.store.get_case(str(target_key)) is None:
                return self._reject(
                    channel,
                    ce_id,
                    RejectReason.REJECTED,
                    f"correction {correction.get('id')} targets unknown case {target_key!r}",
                    markers,
                    data,
                    evidence_id=evidence_id,
                )
            corrected_qty = correction.get("corrected_qty")
            if corrected_qty is None:
                return self._reject(
                    channel,
                    ce_id,
                    RejectReason.REJECTED,
                    f"correction {correction.get('id')} has no corrected_qty",
                    markers,
                    data,
                    evidence_id=evidence_id,
                )
            self.store.add_evidence(evidence)
            self.store.apply_correction(
                str(target_key),
                evidence,
                corrected_qty=float(corrected_qty),
                correction_receipt_id=str(correction["id"]),
                timestamp=timestamp,
            )
            return ProcessOutcome(
                decision=Decision.CORRECTED,
                evidence_id=evidence_id,
                case_key=str(target_key),
                detail=f"applied correction receipt {correction['id']} -> qty {corrected_qty}",
            )

        case_key = f"fact:{evidence.fact_id}:{evidence_id}"
        self.store.add_evidence(evidence)
        self.store.create_singleton_case(case_key, evidence, timestamp=timestamp)
        return ProcessOutcome(
            decision=Decision.ACCEPTED,
            evidence_id=evidence_id,
            case_key=case_key,
            detail=(
                "accepted with provenance conflict recorded" if conflict else "accepted"
            ),
        )

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _site_from_source(source: Any) -> str | None:
        if source is None:
            return None
        text = str(source)
        return text.rsplit("/", 1)[-1] if "/" in text else text

    def _journal_receipt(self, channel: str, receipt: dict[str, Any]) -> None:
        receipt_id = str(receipt.get("id"))
        with self._stats_lock:
            if receipt_id in self._journaled[channel]:
                return
            self._journaled[channel].add(receipt_id)
        journal = self.journals.get(channel)
        if journal is not None:
            journal.append(receipt)

    def _fetch_named_receipt(
        self,
        channel: str,
        receipt_id: Any,
        *,
        expected_kind: str,
        ce_id: str | None,
        markers: dict[str, str],
        data: dict[str, Any],
        evidence_id: str,
    ) -> dict[str, Any] | ProcessOutcome | None:
        if not receipt_id:
            return None
        receipt = self.provider.get_receipt(str(receipt_id))
        if receipt is None:
            return self._reject(
                channel,
                ce_id,
                RejectReason.UNKNOWN_RECEIPT,
                f"referenced {expected_kind} receipt {receipt_id!r} not found externally",
                markers,
                data,
                evidence_id=evidence_id,
            )
        if not self.authority.verify(receipt):
            return self._reject(
                channel,
                ce_id,
                RejectReason.BAD_SIGNATURE,
                f"{expected_kind} receipt {receipt_id!r} has bad signature",
                markers,
                data,
                evidence_id=evidence_id,
            )
        if receipt.get("kind") != expected_kind:
            return self._reject(
                channel,
                ce_id,
                RejectReason.REJECTED,
                f"receipt {receipt_id!r} kind is {receipt.get('kind')!r}, expected {expected_kind!r}",
                markers,
                data,
                evidence_id=evidence_id,
            )
        self._journal_receipt(channel, receipt)
        for association_id in receipt.get("association_receipts", []) or []:
            association = self.provider.get_receipt(str(association_id))
            if association is not None and self.authority.verify(association):
                self._journal_receipt(channel, association)
        return receipt

    def _apply_equivalence(
        self,
        channel: str,
        evidence: EvidenceRecord,
        equivalence: dict[str, Any],
        data: dict[str, Any],
        timestamp: str,
    ) -> ProcessOutcome | None:
        member_ids = {
            str(member.get("evidence_id")) for member in equivalence.get("evidence", [])
        }
        if evidence.evidence_id not in member_ids:
            return None
        attested_qty = equivalence.get("attested_qty")
        if attested_qty is not None and evidence.qty is not None:
            if abs(float(evidence.qty) - float(attested_qty)) > 1e-9:
                self._reject(
                    channel,
                    evidence.ce_id,
                    RejectReason.EQUIVALENCE_QTY_MISMATCH,
                    f"qty {evidence.qty} != equivalence attested {attested_qty}",
                    evidence.markers,
                    data,
                    evidence_id=evidence.evidence_id,
                )
                return ProcessOutcome(
                    decision=Decision.REJECTED,
                    evidence_id=evidence.evidence_id,
                    reason=RejectReason.EQUIVALENCE_QTY_MISMATCH.value,
                )
        for member in equivalence.get("evidence", []):
            member_evidence = self.store.get_evidence(str(member.get("evidence_id")))
            if (
                member_evidence is not None
                and attested_qty is not None
                and member_evidence.qty is not None
            ):
                if abs(float(member_evidence.qty) - float(attested_qty)) > 1e-9:
                    self._reject(
                        channel,
                        evidence.ce_id,
                        RejectReason.EQUIVALENCE_QTY_MISMATCH,
                        f"counterpart {member_evidence.evidence_id} qty mismatch",
                        evidence.markers,
                        data,
                        evidence_id=evidence.evidence_id,
                    )
                    return ProcessOutcome(
                        decision=Decision.REJECTED,
                        evidence_id=evidence.evidence_id,
                        reason=RejectReason.EQUIVALENCE_QTY_MISMATCH.value,
                    )
        self.store.add_evidence(evidence)
        association_ids = list(equivalence.get("association_receipts", []) or [])
        case, created = self.store.create_or_merge_case(
            str(equivalence["case_key"]),
            evidence,
            merge_receipt_id=str(equivalence["id"]),
            primary_evidence_id=str(equivalence["primary_evidence"]),
            association_receipt_ids=association_ids,
            timestamp=timestamp,
        )
        return ProcessOutcome(
            decision=Decision.MERGED,
            evidence_id=evidence.evidence_id,
            case_key=case.case_key,
            detail=(
                f"created equivalence case {case.case_key} from formal receipt {equivalence['id']}"
                if created
                else f"merged into formally confirmed case {case.case_key} via {equivalence['id']}"
            ),
        )

    def _reject(
        self,
        channel: str,
        ce_id: str | None,
        reason: RejectReason,
        detail: str,
        markers: dict[str, str],
        data: dict[str, Any],
        *,
        evidence_id: str | None = None,
    ) -> ProcessOutcome:
        effective_id = evidence_id or f"{channel}:{ce_id or 'unknown'}"
        self.store.add_quarantine(
            QuarantineEntry(
                evidence_id=effective_id,
                channel=channel,
                ce_id=ce_id,
                reason=reason.value,
                detail=detail,
                received_at=self.clock.now().isoformat(),
                raw_summary={
                    "business_source": data.get("business_source"),
                    "fact_id": data.get("fact_id"),
                    "site": data.get("site"),
                    "qty": data.get("qty"),
                    "markers": dict(markers),
                },
            )
        )
        return ProcessOutcome(
            decision=Decision.UNAUTHORIZED
            if reason
            in (
                RejectReason.UNKNOWN_RECEIPT,
                RejectReason.BAD_SIGNATURE,
                RejectReason.WINDOW_MISMATCH,
                RejectReason.CHANNEL_NOT_AUTHORIZED,
                RejectReason.MISSING_BUSINESS_SOURCE,
                RejectReason.MISSING_ISSUED_AT,
            )
            else Decision.REJECTED,
            evidence_id=effective_id,
            reason=reason.value,
            detail=detail,
        )
