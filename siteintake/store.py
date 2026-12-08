"""Thread-safe delivered-case store with idempotent evidence and revisions."""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any

from siteintake.model import CaseRecord, CaseRevision, EvidenceRecord, QuarantineEntry


class DeliveryStore:
    """Single commit point for intake decisions.

    All mutations happen under one short-lived lock; channel workers never
    perform slow I/O or receipt verification while holding it.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._evidence: dict[str, EvidenceRecord] = {}
        self._cases: dict[str, CaseRecord] = {}
        self._quarantine: list[QuarantineEntry] = []
        self._evidence_case: dict[str, str] = {}

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def has_evidence(self, evidence_id: str) -> bool:
        with self._lock:
            return evidence_id in self._evidence

    def get_evidence(self, evidence_id: str) -> EvidenceRecord | None:
        with self._lock:
            return self._evidence.get(evidence_id)

    def all_evidence(self) -> list[EvidenceRecord]:
        with self._lock:
            return list(self._evidence.values())

    def add_evidence(self, evidence: EvidenceRecord) -> None:
        with self._lock:
            self._evidence[evidence.evidence_id] = evidence

    def add_quarantine(self, entry: QuarantineEntry) -> None:
        with self._lock:
            self._quarantine.append(entry)

    def quarantine(self) -> list[QuarantineEntry]:
        with self._lock:
            return list(self._quarantine)

    def get_case(self, case_key: str) -> CaseRecord | None:
        with self._lock:
            return self._cases.get(case_key)

    def all_cases(self) -> list[CaseRecord]:
        with self._lock:
            return list(self._cases.values())

    def case_for_evidence(self, evidence_id: str) -> str | None:
        with self._lock:
            return self._evidence_case.get(evidence_id)

    def create_singleton_case(
        self,
        case_key: str,
        evidence: EvidenceRecord,
        *,
        timestamp: str,
    ) -> CaseRecord:
        with self._lock:
            if case_key in self._cases:
                raise ValueError(f"case already exists: {case_key}")
            case = CaseRecord(
                case_key=case_key,
                fact_id=str(evidence.fact_id),
                case_site=str(evidence.canonical_site),
                business_source=str(evidence.business_source),
                qty=float(evidence.qty or 0.0),
                metric=evidence.metric,
                primary_evidence_id=evidence.evidence_id,
                evidence_ids=[evidence.evidence_id],
                channels=[evidence.channel],
                created_at=timestamp,
                updated_at=timestamp,
                revisions=[
                    CaseRevision(
                        revision=1,
                        qty=float(evidence.qty or 0.0),
                        evidence_id=evidence.evidence_id,
                        receipt_id=evidence.authz_receipt_id,
                        note="initial issuance",
                    )
                ],
            )
            self._cases[case_key] = case
            self._evidence_case[evidence.evidence_id] = case_key
            return case

    def create_or_merge_case(
        self,
        case_key: str,
        evidence: EvidenceRecord,
        *,
        merge_receipt_id: str,
        primary_evidence_id: str,
        association_receipt_ids: list[str],
        timestamp: str,
    ) -> tuple[CaseRecord, bool]:
        """Create an equivalence group or attach evidence to an existing one.

        Returns ``(case, created)``.  The delivered quantity is anchored to
        the formally designated primary evidence and is never summed over
        equivalent members, so dual delivery cannot create duplicate量.
        """

        with self._lock:
            existing = self._cases.get(case_key)
            if existing is None:
                primary = self._evidence.get(primary_evidence_id)
                if primary is None:
                    raise KeyError(
                        f"equivalence primary evidence not ingested yet: {primary_evidence_id}"
                    )
                case = CaseRecord(
                    case_key=case_key,
                    fact_id=str(evidence.fact_id),
                    case_site=str(primary.canonical_site),
                    business_source=str(primary.business_source),
                    qty=float(primary.qty or 0.0),
                    metric=primary.metric,
                    primary_evidence_id=primary_evidence_id,
                    evidence_ids=[],
                    channels=[],
                    merge_receipt_id=merge_receipt_id,
                    association_receipt_ids=list(association_receipt_ids),
                    created_at=timestamp,
                    updated_at=timestamp,
                    revisions=[
                        CaseRevision(
                            revision=1,
                            qty=float(primary.qty or 0.0),
                            evidence_id=primary_evidence_id,
                            receipt_id=primary.authz_receipt_id,
                            note="formal equivalence group primary issuance",
                        )
                    ],
                )
                self._cases[case_key] = case
            else:
                case = existing

            if evidence.evidence_id not in case.evidence_ids:
                case.evidence_ids.append(evidence.evidence_id)
            if evidence.channel not in case.channels:
                case.channels.append(evidence.channel)
            self._evidence_case[evidence.evidence_id] = case_key
            case.updated_at = timestamp
            return case, existing is None

    def apply_correction(
        self,
        case_key: str,
        evidence: EvidenceRecord,
        *,
        corrected_qty: float,
        correction_receipt_id: str,
        timestamp: str,
    ) -> CaseRecord:
        with self._lock:
            case = self._cases.get(case_key)
            if case is None:
                raise KeyError(f"cannot correct unknown case: {case_key}")
            if evidence.evidence_id not in case.evidence_ids:
                case.evidence_ids.append(evidence.evidence_id)
            if evidence.channel not in case.channels:
                case.channels.append(evidence.channel)
            self._evidence_case[evidence.evidence_id] = case_key
            next_revision = len(case.revisions) + 1
            case.revisions.append(
                CaseRevision(
                    revision=next_revision,
                    qty=float(corrected_qty),
                    evidence_id=evidence.evidence_id,
                    receipt_id=correction_receipt_id,
                    note="formally confirmed corrected old issuance",
                )
            )
            case.qty = float(corrected_qty)
            case.updated_at = timestamp
            return case

    def ledger_summary(self) -> dict[str, Any]:
        """Aggregate delivered quantities by adjudicated site and channel."""

        with self._lock:
            by_site: dict[str, float] = defaultdict(float)
            by_channel_evidence: dict[str, int] = defaultdict(int)
            total_qty = 0.0
            revision_count = 0
            for case in self._cases.values():
                by_site[case.case_site] += case.qty
                total_qty += case.qty
                revision_count += len(case.revisions)
            for evidence in self._evidence.values():
                by_channel_evidence[evidence.channel] += 1
            return {
                "case_count": len(self._cases),
                "evidence_count": len(self._evidence),
                "quarantine_count": len(self._quarantine),
                "revision_count": revision_count,
                "total_qty": round(total_qty, 6),
                "qty_by_case_site": {
                    site: round(qty, 6) for site, qty in sorted(by_site.items())
                },
                "evidence_by_channel": dict(sorted(by_channel_evidence.items())),
            }

    def lookup(self, evidence_id: str) -> dict[str, Any] | None:
        with self._lock:
            evidence = self._evidence.get(evidence_id)
            if evidence is None:
                return None
            case_key = self._evidence_case.get(evidence_id)
            case = self._cases.get(case_key) if case_key else None
            return {
                "evidence": _evidence_to_dict(evidence),
                "case_key": case_key,
                "case": _case_to_dict(case) if case else None,
            }


def _evidence_to_dict(evidence: EvidenceRecord) -> dict[str, Any]:
    return {
        "evidence_id": evidence.evidence_id,
        "channel": evidence.channel,
        "ce_id": evidence.ce_id,
        "sdk_display_source": evidence.ce_source,
        "declared_site": evidence.declared_site,
        "payload_site": evidence.payload_site,
        "transport_site": evidence.transport_site,
        "canonical_site": evidence.canonical_site,
        "business_source": evidence.business_source,
        "fact_id": evidence.fact_id,
        "metric": evidence.metric,
        "qty": evidence.qty,
        "issued_at": evidence.issued_at,
        "authz_receipt_id": evidence.authz_receipt_id,
        "authz_valid_from": evidence.authz_valid_from,
        "authz_valid_until": evidence.authz_valid_until,
        "provenance_conflict": evidence.provenance_conflict,
        "display_conflict": evidence.display_conflict,
        "transport_markers": dict(evidence.markers),
        "received_at": evidence.received_at,
    }


def _case_to_dict(case: CaseRecord) -> dict[str, Any]:
    return {
        "case_key": case.case_key,
        "fact_id": case.fact_id,
        "case_site": case.case_site,
        "business_source": case.business_source,
        "qty": case.qty,
        "metric": case.metric,
        "primary_evidence_id": case.primary_evidence_id,
        "evidence_ids": list(case.evidence_ids),
        "channels": list(case.channels),
        "merge_receipt_id": case.merge_receipt_id,
        "association_receipt_ids": list(case.association_receipt_ids),
        "revisions": [
            {
                "revision": revision.revision,
                "qty": revision.qty,
                "evidence_id": revision.evidence_id,
                "receipt_id": revision.receipt_id,
                "note": revision.note,
            }
            for revision in case.revisions
        ],
        "created_at": case.created_at,
        "updated_at": case.updated_at,
    }
