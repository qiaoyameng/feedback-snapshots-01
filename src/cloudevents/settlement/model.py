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

"""Domain objects for daily settlement: ranges, receipts, evidence and manifests."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Mapping


def canonical_json(payload: Any) -> bytes:
    """Serialize ``payload`` into deterministic canonical JSON bytes."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sign_payload(payload: bytes, secret: bytes) -> str:
    """Return the hex HMAC-SHA256 signature of ``payload``."""
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def verify_signature(payload: bytes, signature: str, secret: bytes) -> bool:
    """Constant-time verification of a hex HMAC-SHA256 signature."""
    expected = sign_payload(payload, secret)
    return hmac.compare_digest(expected, signature)


@dataclass(frozen=True)
class SourceRange:
    """Inclusive sequence range consumed from one source."""

    source: str
    first_seq: int
    last_seq: int

    def __post_init__(self) -> None:
        if self.first_seq < 0 or self.last_seq < self.first_seq:
            raise ValueError(
                f"invalid source range {self.source}: {self.first_seq}..{self.last_seq}"
            )

    @property
    def span(self) -> int:
        return self.last_seq - self.first_seq + 1

    def contains(self, seq: int) -> bool:
        return self.first_seq <= seq <= self.last_seq

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "first_seq": self.first_seq,
            "last_seq": self.last_seq,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceRange":
        return cls(
            source=str(data["source"]),
            first_seq=int(data["first_seq"]),
            last_seq=int(data["last_seq"]),
        )


@dataclass(frozen=True)
class SourceGap:
    """Inclusive sequence range still missing from a source at sealing time."""

    source: str
    first_seq: int
    last_seq: int

    @property
    def missing(self) -> int:
        return self.last_seq - self.first_seq + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "first_seq": self.first_seq,
            "last_seq": self.last_seq,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceGap":
        return cls(
            source=str(data["source"]),
            first_seq=int(data["first_seq"]),
            last_seq=int(data["last_seq"]),
        )


@dataclass(frozen=True)
class Receipt:
    """Per-source consumption receipt (来源消费回执)."""

    source: str
    high_watermark: int
    acked_count: int
    last_event_id: str | None
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "high_watermark": self.high_watermark,
            "acked_count": self.acked_count,
            "last_event_id": self.last_event_id,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Receipt":
        return cls(
            source=str(data["source"]),
            high_watermark=int(data["high_watermark"]),
            acked_count=int(data["acked_count"]),
            last_event_id=(
                None
                if data.get("last_event_id") is None
                else str(data["last_event_id"])
            ),
            updated_at=str(data["updated_at"]),
        )


@dataclass(frozen=True)
class EvidenceRecord:
    """Original basis (原始依据) for one event included in a settlement."""

    event_id: str
    source: str
    seq: int
    event_type: str
    event_hash: str
    received_at: str
    included: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "source": self.source,
            "seq": self.seq,
            "event_type": self.event_type,
            "event_hash": self.event_hash,
            "received_at": self.received_at,
            "included": self.included,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceRecord":
        return cls(
            event_id=str(data["event_id"]),
            source=str(data["source"]),
            seq=int(data["seq"]),
            event_type=str(data["event_type"]),
            event_hash=str(data["event_hash"]),
            received_at=str(data["received_at"]),
            included=bool(data["included"]),
        )


@dataclass(frozen=True)
class Manifest:
    """Signed, versioned settlement manifest for one business day."""

    business_day: str
    version: int
    sealed_at: str
    based_on_version: int | None
    sources: tuple[SourceRange, ...]
    gaps: tuple[SourceGap, ...]
    receipts: tuple[Receipt, ...]
    valid_count: int
    revision_count: int
    duplicate_skips: int
    statistics: dict[str, int]
    snapshot_checks: tuple[str, ...]
    carried_statistics: dict[str, int] | None
    evidence: tuple[EvidenceRecord, ...]
    event_digest: str
    receipts_digest: str
    previous_manifest_digest: str | None
    signature: str = field(default="")

    def _unsigned_body(self) -> dict[str, Any]:
        return {
            "business_day": self.business_day,
            "version": self.version,
            "sealed_at": self.sealed_at,
            "based_on_version": self.based_on_version,
            "sources": [
                item.to_dict() for item in sorted(self.sources, key=lambda r: r.source)
            ],
            "gaps": [
                item.to_dict()
                for item in sorted(self.gaps, key=lambda r: (r.source, r.first_seq))
            ],
            "receipts": [
                item.to_dict() for item in sorted(self.receipts, key=lambda r: r.source)
            ],
            "valid_count": self.valid_count,
            "revision_count": self.revision_count,
            "duplicate_skips": self.duplicate_skips,
            "statistics": dict(sorted(self.statistics.items())),
            "snapshot_checks": list(self.snapshot_checks),
            "carried_statistics": (
                None
                if self.carried_statistics is None
                else dict(sorted(self.carried_statistics.items()))
            ),
            "evidence": [
                item.to_dict()
                for item in sorted(
                    self.evidence, key=lambda r: (r.source, r.seq, r.event_id)
                )
            ],
            "event_digest": self.event_digest,
            "receipts_digest": self.receipts_digest,
            "previous_manifest_digest": self.previous_manifest_digest,
        }

    def canonical_body(self) -> bytes:
        return canonical_json(self._unsigned_body())

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_body()).hexdigest()

    def sign(self, secret: bytes) -> "Manifest":
        signature = sign_payload(self.canonical_body(), secret)
        return Manifest(**{**self.__dict__, "signature": signature})

    def verify(self, secret: bytes) -> bool:
        if not self.signature:
            return False
        return verify_signature(self.canonical_body(), self.signature, secret)

    def to_dict(self) -> dict[str, Any]:
        body = self._unsigned_body()
        body["signature"] = self.signature
        return body

    def to_json(self) -> bytes:
        return canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Manifest":
        return cls(
            business_day=str(data["business_day"]),
            version=int(data["version"]),
            sealed_at=str(data["sealed_at"]),
            based_on_version=(
                None
                if data.get("based_on_version") is None
                else int(data["based_on_version"])
            ),
            sources=tuple(SourceRange.from_dict(item) for item in data["sources"]),
            gaps=tuple(SourceGap.from_dict(item) for item in data["gaps"]),
            receipts=tuple(Receipt.from_dict(item) for item in data["receipts"]),
            valid_count=int(data["valid_count"]),
            revision_count=int(data["revision_count"]),
            duplicate_skips=int(data["duplicate_skips"]),
            statistics={
                str(key): int(value) for key, value in data["statistics"].items()
            },
            snapshot_checks=tuple(str(item) for item in data["snapshot_checks"]),
            carried_statistics=(
                None
                if data.get("carried_statistics") is None
                else {
                    str(key): int(value)
                    for key, value in data["carried_statistics"].items()
                }
            ),
            evidence=tuple(EvidenceRecord.from_dict(item) for item in data["evidence"]),
            event_digest=str(data["event_digest"]),
            receipts_digest=str(data["receipts_digest"]),
            previous_manifest_digest=(
                None
                if data.get("previous_manifest_digest") is None
                else str(data["previous_manifest_digest"])
            ),
            signature=str(data.get("signature", "")),
        )
