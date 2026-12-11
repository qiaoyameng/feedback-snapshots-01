"""Data model for original-message retention decisions.

The model deliberately keeps delivery acknowledgements separate from
reconstruction evidence.  An ACK proves that a consumer received a
delivery; it does not prove that any version of the derived artifact can
still be rebuilt after the short-term original is gone.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class ReadContract:
    """A version-specific reader contract.

    A copy is readable only when it is parsed by the exact contract that
    belongs to the artifact version being reconstructed.  ``format_tag``
    is stored inside the payload, so a same-named file in another format
    is rejected instead of being accepted by filename.
    """

    contract_id: str
    family: str
    format_tag: str
    required_keys: tuple[str, ...]
    supported_runtimes: tuple[str, ...]
    description: str = ""


@dataclass(frozen=True)
class InputRequirement:
    """The original-input copy needed to rebuild one artifact version."""

    contract_id: str
    artifact: str
    version: str
    expected_digest: str


@dataclass(frozen=True)
class ArtifactVersion:
    """One retained version of a consumer-visible artifact."""

    artifact: str
    version: str
    consumer: str
    contract_id: str
    expected_digest: str
    output_required: bool = True
    input_requirement: InputRequirement | None = None
    note: str = ""
    impact: str = ""


@dataclass(frozen=True)
class Ack:
    """Delivery acknowledgement, recorded for audit only."""

    consumer: str
    acked_at: str
    delivery_id: str = ""


@dataclass(frozen=True)
class Obligation:
    """A reason an original is still needed.

    ``retention_until`` is the last date on which the consumer-visible
    version must remain reconstructable.  An obligation outside that
    window is not a reason to keep the original.
    """

    artifact: str
    version: str
    retention_until: date
    reason: str = ""
    impact: str = ""


@dataclass(frozen=True)
class Original:
    """A short-term original copy stored in the independent cabinet."""

    original_id: str
    size_bytes: int
    retention_until: date
    short_term: bool
    acks: tuple[Ack, ...] = ()
    obligations: tuple[Obligation, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class CopyMember:
    """One physical file in a copy bundle.

    ``path`` is the consumer-visible output.  ``input_path`` is the
    original-input copy used to rebuild it.  ``state`` must be
    ``"complete"`` before either file may discharge an obligation.
    """

    member_id: str
    artifact: str
    version: str
    path: Path | None
    contract_id: str
    runtime: str
    state: str
    independent: bool
    input_path: Path | None = None
    input_contract_id: str | None = None
    is_control: bool = False
    control_for: str | None = None
    note: str = ""


@dataclass(frozen=True)
class CopyBundle:
    """A cabinet copy that may contain several artifact members."""

    bundle_id: str
    location: str
    members: tuple[CopyMember, ...]


@dataclass(frozen=True)
class Scenario:
    """Everything needed to replay one retention review locally."""

    name: str
    description: str
    as_of: date
    default_runtime: str
    contracts: dict[str, ReadContract]
    versions: dict[tuple[str, str], ArtifactVersion]
    originals: tuple[Original, ...]
    bundles: tuple[CopyBundle, ...]
    source_path: Path

    def members(self) -> tuple[CopyMember, ...]:
        return tuple(
            member
            for bundle in self.bundles
            for member in bundle.members
        )

    def bundle_for(self, member: CopyMember) -> CopyBundle:
        for bundle in self.bundles:
            if member in bundle.members:
                return bundle
        raise KeyError(member.member_id)


@dataclass(frozen=True)
class ReadResult:
    """The result of actually reading one file through one contract."""

    role: str
    path: str
    contract_id: str
    runtime: str
    status: str
    bytes_read: int
    digest: str | None
    expected_digest: str
    digest_match: bool
    state: str = "complete"
    independent: bool = True
    error: str | None = None

    @property
    def accepted(self) -> bool:
        return (
            self.status == "ok"
            and self.digest_match
            and self.state == "complete"
            and self.independent
        )


@dataclass
class CandidateEvidence:
    """Evaluation of one member for one artifact version."""

    member_id: str
    bundle_id: str
    state: str
    independent: bool
    output: ReadResult | None = None
    input: ReadResult | None = None
    reasons: list[str] = field(default_factory=list)

    @property
    def output_accepted(self) -> bool:
        return self.output is not None and self.output.accepted

    @property
    def input_accepted(self) -> bool:
        return self.input is not None and self.input.accepted

    @property
    def accepted(self) -> bool:
        return self.output_accepted or self.input_accepted


@dataclass
class ObligationResult:
    artifact: str
    version: str
    consumer: str
    original_id: str
    retention_until: date
    in_retention: bool
    satisfied: bool
    required_output: bool
    required_input: bool
    candidates: list[CandidateEvidence] = field(default_factory=list)
    controls: list[CandidateEvidence] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    note: str = ""
    impact: str = ""


@dataclass
class OriginalDecision:
    original: Original
    obligations: list[ObligationResult]
    releasable: bool
    decision: str
    basis: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    independent_evidence: bool = False


@dataclass
class BatchResult:
    capacity_bytes: int | None
    released: list[str] = field(default_factory=list)
    deferred_capacity: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    freed_bytes: int = 0
    unused_bytes: int | None = None
    impacts: dict[str, list[str]] = field(default_factory=dict)
    dependencies: dict[str, list[str]] = field(default_factory=dict)
    missing_originals: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class Plan:
    scenario_name: str
    as_of: date
    runtime: str
    decisions: list[OriginalDecision]
    batch: BatchResult


@dataclass
class VersionRecheck:
    artifact: str
    version: str
    consumer: str
    retention_until: date
    in_retention: bool
    contract_id: str
    required_output: bool
    required_input: bool
    candidates: list[CandidateEvidence] = field(default_factory=list)
    controls: list[CandidateEvidence] = field(default_factory=list)
    reconstructable: bool = False
    blockers: list[str] = field(default_factory=list)
    held_by: list[str] = field(default_factory=list)
    impact: str = ""
    note: str = ""


@dataclass
class RecheckReport:
    scenario_name: str
    as_of: date
    runtime: str
    versions: list[VersionRecheck]
    controls: list[CandidateEvidence]
