"""Device definitions, signatures and source provenance.

A *device definition* is the signed statement of how a device shape records
measurements (for example "new shape counts are half-degrees, factor 0.5 to
Celsius").  A measurement record carries :class:`SourceProvenance` pointing at
the exact definition version and its signature.  Records without verifiable
provenance can never be admitted into the current warehouse version.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from .units import CELSIUS, ConversionRule, canonical_json


class Signer:
    """Deterministic HMAC-SHA256 signer for device definitions."""

    def __init__(self, secret: str = "gsb-measure-batch-authority") -> None:  # noqa: S107 - default demo key
        self.secret = secret.encode("utf-8")

    def sign(self, payload: Mapping[str, Any] | str) -> str:
        message = payload if isinstance(payload, str) else canonical_json(payload)
        return hmac.new(
            self.secret, message.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def verify(
        self, payload: Mapping[str, Any] | str, signature: Optional[str]
    ) -> bool:
        if not signature:
            return False
        expected = self.sign(payload)
        return hmac.compare_digest(expected, str(signature))


def utc_now_iso(clock: Optional[callable] = None) -> str:
    current = clock() if clock is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class DeviceDefinition:
    """A signed device definition binding a shape to its recording unit."""

    definition_id: str
    version: str
    shape: str
    recording_unit: str
    factor_to_base: float = 1.0
    base_unit: str = CELSIUS
    signer: str = "device-authority"
    signed_at: Optional[str] = None
    signature: Optional[str] = None
    label: str = ""

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "definition_id": self.definition_id,
            "version": self.version,
            "shape": self.shape,
            "recording_unit": self.recording_unit,
            "factor_to_base": self.factor_to_base,
            "base_unit": self.base_unit,
            "signer": self.signer,
            "signed_at": self.signed_at,
            "label": self.label,
        }

    def signed_copy(
        self, signer: Signer, *, signed_at: Optional[str] = None
    ) -> DeviceDefinition:
        timestamp = signed_at or utc_now_iso()
        unsigned = replace(self, signed_at=timestamp, signature=None)
        signature = signer.sign(unsigned.canonical_payload())
        return replace(unsigned, signature=signature)

    def verify_signature(self, signer: Signer) -> bool:
        return signer.verify(self.canonical_payload(), self.signature)

    def to_rule(self, *, rule_id: Optional[str] = None) -> ConversionRule:
        return ConversionRule(
            rule_id=rule_id or f"rule-{self.definition_id}-{self.version}",
            from_unit=self.recording_unit,
            to_unit=self.base_unit,
            factor=self.factor_to_base,
            definition_id=self.definition_id,
            definition_version=self.version,
            signature=self.signature,
            note=self.label or f"Signed definition {self.definition_id}@{self.version}",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "definition_id": self.definition_id,
            "version": self.version,
            "shape": self.shape,
            "recording_unit": self.recording_unit,
            "factor_to_base": self.factor_to_base,
            "base_unit": self.base_unit,
            "signer": self.signer,
            "signed_at": self.signed_at,
            "signature": self.signature,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeviceDefinition:
        return cls(
            definition_id=data["definition_id"],
            version=data["version"],
            shape=data["shape"],
            recording_unit=data["recording_unit"],
            factor_to_base=float(data.get("factor_to_base", 1.0)),
            base_unit=data.get("base_unit", CELSIUS),
            signer=data.get("signer", "device-authority"),
            signed_at=data.get("signed_at"),
            signature=data.get("signature"),
            label=data.get("label", ""),
        )


@dataclass(frozen=True)
class SourceProvenance:
    """Explicit source/signature attached to an incoming measurement."""

    definition_id: str
    definition_version: str
    signature: str
    signer: Optional[str] = None
    signed_at: Optional[str] = None
    source_document_id: Optional[str] = None
    note: str = ""

    @classmethod
    def from_definition(
        cls,
        definition: DeviceDefinition,
        *,
        source_document_id: Optional[str] = None,
        note: str = "",
    ) -> SourceProvenance:
        if not definition.signature:
            raise ValueError("Device definition must be signed before referencing it")
        return cls(
            definition_id=definition.definition_id,
            definition_version=definition.version,
            signature=definition.signature,
            signer=definition.signer,
            signed_at=definition.signed_at,
            source_document_id=source_document_id,
            note=note,
        )

    def matches(self, definition: DeviceDefinition) -> bool:
        return (
            self.definition_id == definition.definition_id
            and self.definition_version == definition.version
            and bool(self.signature)
            and self.signature == definition.signature
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "definition_id": self.definition_id,
            "definition_version": self.definition_version,
            "signature": self.signature,
            "signer": self.signer,
            "signed_at": self.signed_at,
            "source_document_id": self.source_document_id,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SourceProvenance:
        return cls(
            definition_id=data["definition_id"],
            definition_version=data["definition_version"],
            signature=data["signature"],
            signer=data.get("signer"),
            signed_at=data.get("signed_at"),
            source_document_id=data.get("source_document_id"),
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class SigningInfo:
    """The签发信息 (issuance/signing record) attached to a finished output."""

    definition_id: str
    definition_version: str
    shape: str
    recording_unit: str
    signer: str
    signature: str
    signed_at: Optional[str] = None
    provenance_signature: Optional[str] = None

    @classmethod
    def from_definition_and_source(
        cls, definition: DeviceDefinition, source: Optional[SourceProvenance]
    ) -> SigningInfo:
        return cls(
            definition_id=definition.definition_id,
            definition_version=definition.version,
            shape=definition.shape,
            recording_unit=definition.recording_unit,
            signer=definition.signer,
            signature=definition.signature or "",
            signed_at=definition.signed_at,
            provenance_signature=source.signature if source is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "definition_id": self.definition_id,
            "definition_version": self.definition_version,
            "shape": self.shape,
            "recording_unit": self.recording_unit,
            "signer": self.signer,
            "signature": self.signature,
            "signed_at": self.signed_at,
            "provenance_signature": self.provenance_signature,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SigningInfo:
        return cls(
            definition_id=data["definition_id"],
            definition_version=data["definition_version"],
            shape=data.get("shape", ""),
            recording_unit=data.get("recording_unit", ""),
            signer=data.get("signer", ""),
            signature=data.get("signature", ""),
            signed_at=data.get("signed_at"),
            provenance_signature=data.get("provenance_signature"),
        )
