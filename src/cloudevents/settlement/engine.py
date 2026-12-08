#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Settlement engine: deterministic replay, sealing and reopening."""

from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from cloudevents.settlement.exceptions import (
    ReceiptsPendingError,
    SettlementError,
    SettlementIncompleteError,
    SettlementIntegrityError,
)
from cloudevents.settlement.inbox import EventInbox, InboxRecord
from cloudevents.settlement.model import (
    EvidenceRecord,
    Manifest,
    Receipt,
    SourceGap,
    SourceRange,
    canonical_json,
)

ProgressHook = Callable[[int], None]


@dataclass(frozen=True)
class _KeyState:
    event_id: str
    qty: int
    rev: int
    seq: int


@dataclass(frozen=True)
class ReopenedSettlement:
    """A previously sealed manifest together with its verification results."""

    manifest: Manifest
    signature_valid: bool
    event_digest_valid: bool
    receipts_digest_valid: bool
    chain_valid: bool

    @property
    def verified(self) -> bool:
        return (
            self.signature_valid
            and self.event_digest_valid
            and self.receipts_digest_valid
            and self.chain_valid
        )


class SettlementEngine:
    """Builds and seals daily settlement manifests from a durable inbox.

    A settlement is a pure deterministic function of the inbox contents and the
    already sealed archive: replaying an interrupted run after restart yields the
    same valid counts, pending gaps and evidence as an uninterrupted run.
    """

    def __init__(
        self,
        inbox: EventInbox,
        archive_dir: str | Path,
        secret: bytes,
        clock: Callable[[], datetime] | None = None,
        failure_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.inbox = inbox
        self.archive_dir = Path(archive_dir)
        self.secret = secret
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._failure_hook = failure_hook

    def _fail_if_configured(self, stage: str) -> None:
        if self._failure_hook is not None:
            self._failure_hook(stage)

    # ------------------------------------------------------------------ paths
    def _day_dir(self, business_day: str) -> Path:
        return self.archive_dir / business_day

    def _manifest_path(self, business_day: str, version: int) -> Path:
        return self._day_dir(business_day) / f"manifest-v{version}.json"

    def list_versions(self, business_day: str) -> list[int]:
        day_dir = self._day_dir(business_day)
        if not day_dir.exists():
            return []
        versions = [
            int(path.stem.removeprefix("manifest-v"))
            for path in day_dir.glob("manifest-v*.json")
        ]
        return sorted(versions)

    def _load_manifest(self, business_day: str, version: int) -> Manifest:
        path = self._manifest_path(business_day, version)
        if not path.exists():
            raise FileNotFoundError(f"no manifest v{version} for {business_day}")
        return Manifest.from_dict(json.loads(path.read_bytes()))

    # ---------------------------------------------------------------- digests
    @staticmethod
    def _evidence_digest(evidence: Sequence[EvidenceRecord]) -> str:
        digest = hashlib.sha256()
        for record in sorted(
            evidence, key=lambda item: (item.source, item.seq, item.event_id)
        ):
            digest.update(
                canonical_json(
                    {
                        "event_id": record.event_id,
                        "event_hash": record.event_hash,
                        "included": record.included,
                    }
                )
            )
        return digest.hexdigest()

    @staticmethod
    def _receipts_digest(receipts: Sequence[Receipt]) -> str:
        digest = hashlib.sha256()
        for receipt in sorted(receipts, key=lambda item: item.source):
            digest.update(canonical_json(receipt.to_dict()))
        return digest.hexdigest()

    # ------------------------------------------------------------- replay core
    @staticmethod
    def _record_key(record: InboxRecord) -> str:
        key = record.data.get("key")
        if key is None:
            return str(record.event_id)
        return str(key)

    def _replay(
        self,
        records: Sequence[InboxRecord],
        on_progress: ProgressHook | None = None,
    ) -> dict[str, Any]:
        # Per (source, seq) handling makes snapshot/increment double delivery and
        # late revisions deterministic regardless of arrival order.
        seq_groups: dict[tuple[str, int], list[InboxRecord]] = defaultdict(list)
        for record in records:
            seq_groups[(record.source, record.seq)].append(record)

        ledger: dict[tuple[str, str], _KeyState] = {}
        evidence: list[EvidenceRecord] = []
        duplicate_skips = 0
        revision_count = 0
        source_seqs: dict[str, set[int]] = defaultdict(set)
        stats: dict[str, int] = defaultdict(int)

        processed = 0
        for (source, seq), group in sorted(
            seq_groups.items(), key=lambda item: (item[0][0], item[0][1])
        ):
            unique_by_hash: dict[str, InboxRecord] = {}
            for record in group:
                unique_by_hash.setdefault(record.event_hash, record)
            duplicate_skips += len(group) - len(unique_by_hash)

            chosen = max(
                unique_by_hash.values(),
                key=lambda record: (
                    int(record.data.get("rev", 0)),
                    record.received_at,
                ),
            )
            for record in group:
                evidence.append(
                    EvidenceRecord(
                        event_id=record.event_id,
                        source=record.source,
                        seq=record.seq,
                        event_type=record.event_type,
                        event_hash=record.event_hash,
                        received_at=record.received_at,
                        included=(record.event_id == chosen.event_id),
                    )
                )

            source_seqs[source].add(seq)
            business_key = (source, self._record_key(chosen))
            op = str(chosen.data.get("op", "increment"))
            qty = int(chosen.data.get("qty", 0))
            is_key_revision = business_key in ledger
            is_revision = (
                len(unique_by_hash) > 1
                or int(chosen.data.get("rev", 0)) > 0
                or is_key_revision
            )
            revision_count += int(is_revision)

            if op == "snapshot" or not is_key_revision:
                ledger[business_key] = _KeyState(
                    event_id=chosen.event_id,
                    qty=qty,
                    rev=int(chosen.data.get("rev", 0)),
                    seq=seq,
                )
            else:
                previous = ledger[business_key]
                ledger[business_key] = _KeyState(
                    event_id=chosen.event_id,
                    qty=previous.qty + qty if op == "increment" else qty,
                    rev=int(chosen.data.get("rev", previous.rev)),
                    seq=seq,
                )
            if is_revision and op != "snapshot":
                stats[f"{source}.revisions"] += 1
            stats[f"{source}.events"] += 1

            processed += 1
            if on_progress is not None:
                on_progress(processed)

        valid_count = len(ledger)
        total_qty = sum(state.qty for state in ledger.values())
        stats["valid_count"] = valid_count
        stats["total_qty"] = total_qty
        for source, seqs in source_seqs.items():
            stats[f"{source}.valid"] = sum(1 for (src, _key) in ledger if src == source)
            stats[f"{source}.max_seq"] = max(seqs)

        return {
            "ledger": ledger,
            "evidence": tuple(evidence),
            "duplicate_skips": duplicate_skips,
            "revision_count": revision_count,
            "source_seqs": source_seqs,
            "statistics": dict(stats),
        }

    @staticmethod
    def _gaps(
        source_seqs: dict[str, set[int]],
        expected_counts: dict[str, int],
    ) -> list[SourceGap]:
        gaps: list[SourceGap] = []
        for source in sorted(expected_counts):
            present = source_seqs.get(source, set())
            missing = sorted(
                seq
                for seq in range(1, expected_counts[source] + 1)
                if seq not in present
            )
            if not missing:
                continue
            run_start = missing[0]
            previous = missing[0]
            for seq in missing[1:]:
                if seq != previous + 1:
                    gaps.append(SourceGap(source, run_start, previous))
                    run_start = seq
                previous = seq
            gaps.append(SourceGap(source, run_start, previous))
        return gaps

    @staticmethod
    def _ranges(source_seqs: dict[str, set[int]]) -> tuple[SourceRange, ...]:
        return tuple(
            SourceRange(source=source, first_seq=min(seqs), last_seq=max(seqs))
            for source, seqs in sorted(source_seqs.items())
        )

    # --------------------------------------------------------------- sealing
    def settle(
        self,
        business_day: str,
        expected_counts: dict[str, int],
        *,
        force_publish: bool = False,
        on_progress: ProgressHook | None = None,
    ) -> Manifest:
        """Run a full settlement pass and seal the next manifest version.

        :param expected_counts: declared consumption position per source, i.e.
            the number of sequences the night volume expects from each source.
        :param force_publish: seal even when sources under-delivered or receipts
            are delayed; the pending ranges are recorded in the manifest.
        """
        records = list(self.inbox.stream(business_day))
        result = self._replay(records, on_progress=on_progress)
        self._fail_if_configured("after_replay")
        gaps = self._gaps(result["source_seqs"], expected_counts)
        if gaps and not force_publish:
            raise SettlementIncompleteError(business_day, gaps)

        self._ack_all(records)
        self._fail_if_configured("after_ack")
        pending = self.inbox.unacked_sources(business_day)
        if pending and not force_publish:
            raise ReceiptsPendingError(business_day, pending)

        receipts = self._receipts_for_sources(
            business_day, result["source_seqs"].keys()
        )
        return self._seal(
            business_day=business_day,
            result=result,
            gaps=tuple(gaps),
            receipts=tuple(receipts.values()),
            snapshot_checks=(
                "full-replay",
                *[
                    f"{source}:{expected_counts[source]}"
                    for source in sorted(expected_counts)
                ],
            ),
            carried_statistics=None,
        )

    def _ack_all(self, records: Sequence[InboxRecord]) -> None:
        batch_size = 1000
        for start in range(0, len(records), batch_size):
            self.inbox.ack_batch(records[start : start + batch_size])

    def patch(
        self,
        business_day: str,
        source: str,
        seq_from: int,
        seq_to: int,
    ) -> Manifest:
        """Fill a small late slice of one source without replaying the volume.

        The previously sealed consumption ranges and signed statistics are
        carried into the new version; only the requested slice is read from the
        inbox, keeping actual reads far below a full reopen.
        """
        versions = self.list_versions(business_day)
        if not versions:
            raise FileNotFoundError(
                f"cannot patch {business_day}: no sealed manifest exists"
            )
        previous = self._load_manifest(business_day, versions[-1])
        if not previous.verify(self.secret):
            raise SettlementIntegrityError(
                f"manifest v{previous.version} failed signature verification"
            )

        slice_records = list(
            self.inbox.stream(
                business_day,
                source=source,
                seq_from=seq_from,
                seq_to=seq_to,
                include_acked=False,
            )
        )
        if not slice_records:
            raise SettlementError(
                f"no unacked events in {source}[{seq_from}..{seq_to}] to patch"
            )
        self._fail_if_configured("before_patch_seal")
        self.inbox.ack_batch(slice_records)

        delta = self._replay(slice_records)
        new_seqs = delta["source_seqs"][source]
        carried_stats = dict(previous.statistics)
        merged_stats = dict(carried_stats)
        merged_stats[f"{source}.events"] = merged_stats.get(
            f"{source}.events", 0
        ) + len(new_seqs)
        merged_stats[f"{source}.revisions"] = merged_stats.get(
            f"{source}.revisions", 0
        ) + delta["statistics"].get(f"{source}.revisions", 0)
        merged_stats[f"{source}.valid"] = merged_stats.get(f"{source}.valid", 0) + len(
            delta["ledger"]
        )
        merged_stats[f"{source}.max_seq"] = max(
            merged_stats.get(f"{source}.max_seq", 0),
            delta["statistics"][f"{source}.max_seq"],
        )
        merged_stats["valid_count"] = carried_stats.get("valid_count", 0) + len(
            delta["ledger"]
        )
        merged_stats["total_qty"] = carried_stats.get("total_qty", 0) + sum(
            state.qty for state in delta["ledger"].values()
        )

        prior_ranges = {item.source: item for item in previous.sources}
        old = prior_ranges.get(source)
        first = min(new_seqs) if old is None else min(old.first_seq, min(new_seqs))
        last = max(new_seqs) if old is None else max(old.last_seq, max(new_seqs))
        prior_ranges[source] = SourceRange(source, first, last)

        expected_counts = self._expected_from_checks(previous.snapshot_checks)
        merged_seqs = {
            item.source: set(range(item.first_seq, item.last_seq + 1))
            for item in prior_ranges.values()
        }
        merged_seqs[source] = merged_seqs.get(source, set()) | new_seqs
        prior_gaps = self._gaps(merged_seqs, expected_counts)

        receipts_by_source = {receipt.source: receipt for receipt in previous.receipts}
        current = self.inbox.get_receipt(business_day, source)
        if current is not None:
            receipts_by_source[source] = current

        evidence = tuple(
            sorted(
                previous.evidence + delta["evidence"],
                key=lambda item: (item.source, item.seq, item.event_id),
            )
        )
        result = {
            "evidence": evidence,
            "duplicate_skips": previous.duplicate_skips + delta["duplicate_skips"],
            "revision_count": previous.revision_count + delta["revision_count"],
            "source_seqs": merged_seqs,
            "statistics": merged_stats,
        }
        return self._seal(
            business_day=business_day,
            result=result,
            gaps=tuple(sorted(prior_gaps, key=lambda gap: (gap.source, gap.first_seq))),
            receipts=tuple(
                sorted(receipts_by_source.values(), key=lambda item: item.source)
            ),
            snapshot_checks=previous.snapshot_checks
            + (f"patch:{source}[{seq_from}..{seq_to}]",),
            carried_statistics=carried_stats,
            based_on_version=previous.version,
        )

    @staticmethod
    def _expected_from_checks(
        snapshot_checks: tuple[str, ...],
    ) -> dict[str, int]:
        expected: dict[str, int] = {}
        for check in snapshot_checks:
            if ":" not in check:
                continue
            source, raw_count = check.split(":", 1)
            try:
                expected[source] = int(raw_count)
            except ValueError:
                continue
        return expected

    # ------------------------------------------------------------- internals
    def _receipts_for_sources(
        self, business_day: str, sources: Any
    ) -> dict[str, Receipt]:
        receipts: dict[str, Receipt] = {}
        for source in sorted(sources):
            receipt = self.inbox.get_receipt(business_day, source)
            if receipt is not None:
                receipts[source] = receipt
        return receipts

    def _seal(
        self,
        business_day: str,
        result: dict[str, Any],
        gaps: tuple[SourceGap, ...],
        receipts: tuple[Receipt, ...],
        snapshot_checks: tuple[str, ...],
        carried_statistics: dict[str, int] | None,
        based_on_version: int | None = None,
    ) -> Manifest:
        versions = self.list_versions(business_day)
        version = (versions[-1] + 1) if versions else 1
        previous_digest: str | None = None
        if versions:
            previous_manifest = self._load_manifest(business_day, versions[-1])
            if not previous_manifest.verify(self.secret):
                raise SettlementIntegrityError(
                    f"manifest v{previous_manifest.version} signature is invalid"
                )
            previous_digest = previous_manifest.digest()

        manifest = Manifest(
            business_day=business_day,
            version=version,
            sealed_at=self._clock().isoformat(),
            based_on_version=based_on_version,
            sources=self._ranges(result["source_seqs"]),
            gaps=gaps,
            receipts=receipts,
            valid_count=int(result["statistics"]["valid_count"]),
            revision_count=result["revision_count"],
            duplicate_skips=result["duplicate_skips"],
            statistics=dict(sorted(result["statistics"].items())),
            snapshot_checks=tuple(snapshot_checks),
            carried_statistics=carried_statistics,
            evidence=result["evidence"],
            event_digest=self._evidence_digest(result["evidence"]),
            receipts_digest=self._receipts_digest(receipts),
            previous_manifest_digest=previous_digest,
        ).sign(self.secret)

        day_dir = self._day_dir(business_day)
        day_dir.mkdir(parents=True, exist_ok=True)
        target = self._manifest_path(business_day, version)
        temporary = target.with_suffix(".tmp")
        self._fail_if_configured("before_manifest_write")
        temporary.write_bytes(manifest.to_json())
        os.replace(temporary, target)
        return manifest

    # -------------------------------------------------------------- reopening
    def reopen(
        self,
        business_day: str,
        version: int | None = None,
    ) -> ReopenedSettlement:
        versions = self.list_versions(business_day)
        if not versions:
            raise FileNotFoundError(f"no sealed manifest for {business_day}")
        chosen = versions[-1] if version is None else version
        manifest = self._load_manifest(business_day, chosen)

        signature_valid = manifest.verify(self.secret)
        event_digest_valid = (
            self._evidence_digest(manifest.evidence) == manifest.event_digest
        )
        receipts_digest_valid = (
            self._receipts_digest(manifest.receipts) == manifest.receipts_digest
        )
        chain_valid = True
        if manifest.previous_manifest_digest is not None:
            prior = self._load_manifest(business_day, chosen - 1)
            chain_valid = (
                prior.digest() == manifest.previous_manifest_digest
                and prior.verify(self.secret)
            )

        reopened = ReopenedSettlement(
            manifest=manifest,
            signature_valid=signature_valid,
            event_digest_valid=event_digest_valid,
            receipts_digest_valid=receipts_digest_valid,
            chain_valid=chain_valid,
        )
        if not reopened.verified:
            raise SettlementIntegrityError(
                f"manifest v{chosen} for {business_day} failed verification: "
                f"signature={signature_valid}, events={event_digest_valid}, "
                f"receipts={receipts_digest_valid}, chain={chain_valid}"
            )
        return reopened
