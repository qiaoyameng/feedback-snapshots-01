"""Local ingestion entry point for night-directory catalog feeds.

A supplier serves every directory issue from one address and may answer with
either JSON or a stop-gap HTML document.  Parsel reads both representations.
This module turns a response into typed
:class:`PartitionDeclaration` objects and feeds them to a
:class:`CatalogIngest`, which keeps the per-issue state required before a
whole issue may replace the currently published catalog.

Readiness is never inferred from an HTTP success code or from an empty parse
result: a partition counts as ready only when a representation explicitly
carries its own ready marker.  Ready partitions may legitimately have no
members.  When two representations of the same issue and partition disagree
on version or member scope, only that partition is quarantined and both
incoming documents are retained until the supplier corrects it with a new
sequence number.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from parsel import Selector


class Format(StrEnum):
    """Wire format of a received representation."""

    JSON = "json"
    HTML = "html"


class PartitionStatus(StrEnum):
    """Lifecycle of one partition within one issue."""

    PENDING = "pending"
    READY = "ready"
    CONFLICT = "conflict"


class ReceiptStatus(StrEnum):
    """Outcome recorded for a single :meth:`CatalogIngest.receive` call."""

    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    IGNORED = "ignored"
    CONFLICT = "conflict"
    REJECTED = "rejected"


class CatalogParseError(ValueError):
    """Raised when a payload cannot be read as a catalog representation."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class PartitionDeclaration:
    """One partition section read from one received document."""

    issue: str
    partition: str
    version: int
    ready: bool
    members: tuple[str, ...]
    format: Format
    source_url: str
    payload: str


@dataclass(frozen=True, slots=True)
class ParsedIssue:
    """Everything read from one response document."""

    issue: str
    manifest: tuple[str, ...]
    ready: bool
    declarations: tuple[PartitionDeclaration, ...]
    format: Format
    source_url: str
    payload: str


@dataclass(frozen=True, slots=True)
class Receipt:
    """Acknowledgement recorded per received document."""

    source_url: str
    format: Format
    issue: str | None
    status: ReceiptStatus
    partitions: tuple[str, ...]
    conflicts: tuple[str, ...] = ()
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class RepresentationRef:
    """Pointer to the document backing an accepted partition."""

    format: Format
    source_url: str


@dataclass(frozen=True, slots=True)
class PublishedPartition:
    """A partition as it appears in a whole-issue publication."""

    partition: str
    version: int
    members: tuple[str, ...]
    representations: tuple[RepresentationRef, ...]


@dataclass(frozen=True, slots=True)
class Publication:
    """The external catalog, always covering one complete issue."""

    issue: str
    manifest: tuple[str, ...]
    partitions: tuple[PublishedPartition, ...]


@dataclass(frozen=True, slots=True)
class PartitionSnapshot:
    """Read-only view of one partition state."""

    partition: str
    status: PartitionStatus
    version: int | None
    members: tuple[str, ...]
    formats: tuple[Format, ...]
    evidence_count: int


@dataclass(frozen=True, slots=True)
class IssueSnapshot:
    """Read-only view of one issue, including its publication candidate."""

    issue: str
    manifest: tuple[str, ...]
    ready: bool
    complete: bool
    partitions: tuple[PartitionSnapshot, ...]
    candidate: Publication | None


@dataclass(frozen=True, slots=True)
class ReceiveResult:
    """What a :meth:`CatalogIngest.receive` call changed."""

    receipt: Receipt
    parsed: ParsedIssue | None
    published: Publication | None


@dataclass(slots=True)
class _PartitionState:
    status: PartitionStatus = PartitionStatus.PENDING
    version: int | None = None
    members: tuple[str, ...] = ()
    representations: dict[Format, PartitionDeclaration] = field(default_factory=dict)
    evidence: list[PartitionDeclaration] = field(default_factory=list)
    conflict_version: int | None = None
    conflict_reps: list[PartitionDeclaration] = field(default_factory=list)

    def snapshot(self, partition: str) -> PartitionSnapshot:
        return PartitionSnapshot(
            partition=partition,
            status=self.status,
            version=self.version,
            members=tuple(self.members),
            formats=tuple(sorted(self.representations)),
            evidence_count=len(self.evidence),
        )


@dataclass(slots=True)
class _IssueState:
    issue: str
    manifest: tuple[str, ...] = ()
    ready: bool = False
    partitions: dict[str, _PartitionState] = field(default_factory=dict)

    def state_for(self, partition: str) -> _PartitionState:
        if partition not in self.partitions:
            self.partitions[partition] = _PartitionState()
        return self.partitions[partition]


def detect_format(payload: str, content_type: str | None = None) -> Format:
    """Determine the wire format from the HTTP content type or the body."""
    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        if "json" in mime:
            return Format.JSON
        if "html" in mime:
            return Format.HTML
    return Format.JSON if payload.lstrip()[:1] in {"{", "["} else Format.HTML


def parse_catalog(
    payload: str, source_url: str, content_type: str | None = None
) -> ParsedIssue:
    """Parse one supplier response into a :class:`ParsedIssue`.

    Raises :class:`CatalogParseError` when the document is not a catalog
    representation at all.  A well-formed document that simply declares no
    partition sections parses successfully; such an empty result never proves
    readiness on its own.
    """
    fmt = detect_format(payload, content_type)
    if fmt is Format.JSON:
        return _parse_json(payload, source_url)
    return _parse_html(payload, source_url)


def _require_issue(issue: Any, source_url: str) -> str:
    if not isinstance(issue, str) or not issue:
        msg = f"catalog response from {source_url} carries no issue identifier"
        raise CatalogParseError(msg)
    return issue


def _require_manifest(
    manifest: list[Any], issue: str, source_url: str
) -> tuple[str, ...]:
    if not manifest or not all(isinstance(name, str) and name for name in manifest):
        msg = (
            f"catalog response for issue {issue!r} from {source_url} declares "
            "no complete partition list"
        )
        raise CatalogParseError(msg)
    return tuple(manifest)


def _parse_json(payload: str, source_url: str) -> ParsedIssue:
    try:
        json.loads(payload)
    except (TypeError, ValueError) as exc:
        msg = f"invalid JSON catalog response from {source_url}: {exc}"
        raise CatalogParseError(msg) from exc

    selector = Selector(text=payload, type="json")
    issue = _require_issue(selector.jmespath("issue").get(), source_url)
    manifest = _require_manifest(
        selector.jmespath("partitions[*]").getall(), issue, source_url
    )
    ready = selector.jmespath("ready").get() is True

    declarations: list[PartitionDeclaration] = []
    for node in selector.jmespath("catalog[*]"):
        partition = node.jmespath("partition").get()
        if not isinstance(partition, str) or not partition:
            msg = f"catalog entry without partition id in issue {issue!r} from {source_url}"
            raise CatalogParseError(msg)
        version = node.jmespath("version").get()
        if not isinstance(version, int) or isinstance(version, bool):
            msg = (
                f"partition {partition!r} in issue {issue!r} from {source_url} "
                "has no integer version"
            )
            raise CatalogParseError(msg)
        declarations.append(
            PartitionDeclaration(
                issue=issue,
                partition=partition,
                version=version,
                ready=node.jmespath("ready").get() is True,
                members=tuple(node.jmespath("members[*]").getall()),
                format=Format.JSON,
                source_url=source_url,
                payload=payload,
            )
        )

    return ParsedIssue(
        issue=issue,
        manifest=manifest,
        ready=ready,
        declarations=tuple(declarations),
        format=Format.JSON,
        source_url=source_url,
        payload=payload,
    )


def _parse_html(payload: str, source_url: str) -> ParsedIssue:
    selector = Selector(text=payload, type="html")
    roots = selector.css("article.catalog")
    if len(roots) != 1:
        msg = f"HTML catalog response from {source_url} has no unique article.catalog root"
        raise CatalogParseError(msg)
    root = roots[0]

    issue = _require_issue(root.attrib.get("data-issue"), source_url)
    manifest = _require_manifest(
        root.css("ol.partition-list li::attr(data-partition)").getall(),
        issue,
        source_url,
    )
    ready = root.attrib.get("data-ready", "").strip().lower() == "true"

    declarations: list[PartitionDeclaration] = []
    for section in root.css("section.partition"):
        partition = section.attrib.get("data-partition", "")
        if not partition:
            msg = f"catalog section without data-partition in issue {issue!r} from {source_url}"
            raise CatalogParseError(msg)
        raw_version = section.attrib.get("data-version")
        try:
            version = int(raw_version) if raw_version is not None else None
        except (TypeError, ValueError):
            version = None
        if version is None:
            msg = (
                f"partition {partition!r} in issue {issue!r} from {source_url} "
                "has no integer data-version"
            )
            raise CatalogParseError(msg)
        declarations.append(
            PartitionDeclaration(
                issue=issue,
                partition=partition,
                version=version,
                ready=section.attrib.get("data-ready", "").strip().lower() == "true",
                members=tuple(section.css("li.member::attr(data-member)").getall()),
                format=Format.HTML,
                source_url=source_url,
                payload=payload,
            )
        )

    return ParsedIssue(
        issue=issue,
        manifest=manifest,
        ready=ready,
        declarations=tuple(declarations),
        format=Format.HTML,
        source_url=source_url,
        payload=payload,
    )


class CatalogIngest:
    """Stateful local entry point for catalog feed responses.

    Feed every response from the supplier address to :meth:`receive`.  The
    ingest keeps evidence per issue and partition and only swaps the
    externally published catalog once every partition declared by an issue
    holds a ready representation of that same issue.
    """

    __slots__ = (
        "_issue_seq",
        "_issues",
        "_next_seq",
        "publication",
        "receipts",
    )

    def __init__(self) -> None:
        self._issues: dict[str, _IssueState] = {}
        self._issue_seq: dict[str, int] = {}
        self._next_seq = 0
        self.publication: Publication | None = None
        self.receipts: list[Receipt] = []

    @property
    def issues(self) -> tuple[str, ...]:
        return tuple(self._issues)

    def receive(
        self,
        payload: str,
        source_url: str,
        content_type: str | None = None,
    ) -> ReceiveResult:
        """Ingest one supplier response and return its receipt."""
        try:
            parsed = parse_catalog(payload, source_url, content_type)
        except CatalogParseError as exc:
            receipt = Receipt(
                source_url=source_url,
                format=detect_format(payload, content_type),
                issue=None,
                status=ReceiptStatus.REJECTED,
                partitions=(),
                detail=str(exc),
            )
            self.receipts.append(receipt)
            return ReceiveResult(receipt=receipt, parsed=None, published=None)

        if parsed.issue not in self._issues:
            self._issues[parsed.issue] = _IssueState(parsed.issue)
            self._issue_seq[parsed.issue] = self._next_seq
            self._next_seq += 1
        issue_state = self._issues[parsed.issue]
        if not issue_state.manifest:
            issue_state.manifest = parsed.manifest
        issue_state.ready = parsed.ready

        touched: list[str] = []
        conflicts: list[str] = []
        accepted_any = False
        ignored_any = False
        duplicate_any = False
        for declaration in parsed.declarations:
            touched.append(declaration.partition)
            outcome = self._absorb(issue_state, declaration)
            if outcome is ReceiptStatus.ACCEPTED:
                accepted_any = True
            elif outcome is ReceiptStatus.CONFLICT:
                conflicts.append(declaration.partition)
            elif outcome is ReceiptStatus.IGNORED:
                ignored_any = True
            else:
                duplicate_any = True

        candidate = self._build_publication(issue_state)
        published = self._publish(candidate)

        if conflicts:
            status = ReceiptStatus.CONFLICT
        elif accepted_any:
            status = ReceiptStatus.ACCEPTED
        elif ignored_any or not touched:
            status = ReceiptStatus.IGNORED
        elif duplicate_any:
            status = ReceiptStatus.DUPLICATE
        else:
            status = ReceiptStatus.IGNORED
        receipt = Receipt(
            source_url=source_url,
            format=parsed.format,
            issue=parsed.issue,
            status=status,
            partitions=tuple(touched),
            conflicts=tuple(conflicts),
        )
        self.receipts.append(receipt)
        return ReceiveResult(receipt=receipt, parsed=parsed, published=published)

    def _absorb(
        self, issue_state: _IssueState, declaration: PartitionDeclaration
    ) -> ReceiptStatus:
        partition_state = issue_state.state_for(declaration.partition)

        if partition_state.status is PartitionStatus.CONFLICT:
            return self._handle_conflict(partition_state, declaration)

        if self._has_evidence(partition_state, declaration):
            return ReceiptStatus.DUPLICATE

        if not declaration.ready:
            partition_state.evidence.append(declaration)
            return ReceiptStatus.IGNORED

        existing = partition_state.representations.get(declaration.format)
        if existing is not None:
            partition_state.evidence.append(declaration)
            self._quarantine(partition_state, existing, declaration)
            return ReceiptStatus.CONFLICT

        if partition_state.representations:
            other = next(iter(partition_state.representations.values()))
            if (
                other.version != declaration.version
                or other.members != declaration.members
            ):
                partition_state.evidence.append(declaration)
                self._quarantine(partition_state, other, declaration)
                return ReceiptStatus.CONFLICT

        partition_state.evidence.append(declaration)
        partition_state.representations[declaration.format] = declaration
        partition_state.status = PartitionStatus.READY
        partition_state.version = declaration.version
        partition_state.members = declaration.members
        return ReceiptStatus.ACCEPTED

    @staticmethod
    def _same_representation(
        first: PartitionDeclaration, second: PartitionDeclaration
    ) -> bool:
        return (
            first.format == second.format
            and first.version == second.version
            and first.ready == second.ready
            and first.members == second.members
        )

    def _has_evidence(
        self,
        partition_state: _PartitionState,
        declaration: PartitionDeclaration,
    ) -> bool:
        return any(
            self._same_representation(declaration, prior)
            for prior in partition_state.evidence
        )

    def _handle_conflict(
        self, partition_state: _PartitionState, declaration: PartitionDeclaration
    ) -> ReceiptStatus:
        repeated = self._has_evidence(partition_state, declaration)
        conflict_version = partition_state.conflict_version
        if declaration.ready and (
            conflict_version is None or declaration.version > conflict_version
        ):
            if not repeated:
                partition_state.evidence.append(declaration)
            partition_state.status = PartitionStatus.READY
            partition_state.conflict_version = None
            partition_state.conflict_reps = []
            partition_state.representations = {declaration.format: declaration}
            partition_state.version = declaration.version
            partition_state.members = declaration.members
            return ReceiptStatus.ACCEPTED
        if not repeated:
            partition_state.evidence.append(declaration)
            return ReceiptStatus.CONFLICT
        return ReceiptStatus.DUPLICATE

    def _quarantine(
        self,
        partition_state: _PartitionState,
        first: PartitionDeclaration,
        second: PartitionDeclaration,
    ) -> None:
        partition_state.status = PartitionStatus.CONFLICT
        partition_state.conflict_version = max(first.version, second.version)
        partition_state.conflict_reps = [first, second]
        partition_state.representations = {}
        partition_state.version = None
        partition_state.members = ()

    def _build_publication(self, issue_state: _IssueState) -> Publication | None:
        if not issue_state.manifest:
            return None
        published_partitions: list[PublishedPartition] = []
        for name in issue_state.manifest:
            partition_state = issue_state.partitions.get(name)
            if (
                partition_state is None
                or partition_state.status is not PartitionStatus.READY
            ):
                return None
            refs = tuple(
                RepresentationRef(format=fmt, source_url=decl.source_url)
                for fmt, decl in sorted(partition_state.representations.items())
            )
            assert partition_state.version is not None
            published_partitions.append(
                PublishedPartition(
                    partition=name,
                    version=partition_state.version,
                    members=partition_state.members,
                    representations=refs,
                )
            )
        return Publication(
            issue=issue_state.issue,
            manifest=issue_state.manifest,
            partitions=tuple(published_partitions),
        )

    def _publish(self, candidate: Publication | None) -> Publication | None:
        if candidate is None:
            return None
        if self.publication is None:
            self.publication = candidate
            return candidate
        if candidate.issue == self.publication.issue:
            if candidate != self.publication:
                self.publication = candidate
                return candidate
            return None
        if self._issue_seq[candidate.issue] > self._issue_seq[self.publication.issue]:
            self.publication = candidate
            return candidate
        return None

    def snapshot(self, issue: str) -> IssueSnapshot:
        """Return the current candidate state of one issue."""
        if issue not in self._issues:
            msg = f"unknown issue {issue!r}"
            raise KeyError(msg)
        issue_state = self._issues[issue]
        partitions = []
        for name in issue_state.manifest or tuple(issue_state.partitions):
            state = issue_state.partitions.get(name)
            if state is None:
                partitions.append(
                    PartitionSnapshot(
                        partition=name,
                        status=PartitionStatus.PENDING,
                        version=None,
                        members=(),
                        formats=(),
                        evidence_count=0,
                    )
                )
            else:
                snap = state.snapshot(name)
                partitions.append(
                    PartitionSnapshot(
                        partition=name,
                        status=snap.status,
                        version=snap.version,
                        members=snap.members,
                        formats=snap.formats,
                        evidence_count=snap.evidence_count,
                    )
                )
        candidate = self._build_publication(issue_state)
        return IssueSnapshot(
            issue=issue,
            manifest=issue_state.manifest,
            ready=issue_state.ready,
            complete=candidate is not None,
            partitions=tuple(partitions),
            candidate=candidate,
        )

    def evidence(self, issue: str, partition: str) -> tuple[PartitionDeclaration, ...]:
        """Return every retained document section for an issue partition."""
        issue_state = self._issues[issue]
        return tuple(issue_state.state_for(partition).evidence)

    def conflict_evidence(
        self, issue: str, partition: str
    ) -> tuple[PartitionDeclaration, ...]:
        """Return the two contradictory representations held in quarantine."""
        issue_state = self._issues[issue]
        return tuple(issue_state.state_for(partition).conflict_reps)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full ingest state, including retained payloads."""
        issues: dict[str, Any] = {}
        for issue, issue_state in self._issues.items():
            issues[issue] = {
                "manifest": list(issue_state.manifest),
                "ready": issue_state.ready,
                "partitions": {
                    name: {
                        "status": state.status.value,
                        "version": state.version,
                        "members": list(state.members),
                        "representations": {
                            fmt.value: _declaration_to_dict(decl)
                            for fmt, decl in state.representations.items()
                        },
                        "evidence": [
                            _declaration_to_dict(decl) for decl in state.evidence
                        ],
                        "conflict_version": state.conflict_version,
                        "conflict_reps": [
                            _declaration_to_dict(decl) for decl in state.conflict_reps
                        ],
                    }
                    for name, state in issue_state.partitions.items()
                },
            }
        return {
            "issues": issues,
            "issue_seq": dict(self._issue_seq),
            "next_seq": self._next_seq,
            "publication": None
            if self.publication is None
            else _publication_to_dict(self.publication),
            "receipts": [_receipt_to_dict(receipt) for receipt in self.receipts],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CatalogIngest:
        """Rebuild an ingest from :meth:`to_dict` output."""
        ingest = cls()
        for issue, issue_data in data["issues"].items():
            issue_state = _IssueState(
                issue=issue,
                manifest=tuple(issue_data["manifest"]),
                ready=issue_data["ready"],
            )
            for name, state_data in issue_data["partitions"].items():
                state = _PartitionState(
                    status=PartitionStatus(state_data["status"]),
                    version=state_data["version"],
                    members=tuple(state_data["members"]),
                    representations={
                        Format(fmt): _declaration_from_dict(decl)
                        for fmt, decl in state_data["representations"].items()
                    },
                    evidence=[
                        _declaration_from_dict(decl) for decl in state_data["evidence"]
                    ],
                    conflict_version=state_data["conflict_version"],
                    conflict_reps=[
                        _declaration_from_dict(decl)
                        for decl in state_data["conflict_reps"]
                    ],
                )
                issue_state.partitions[name] = state
            ingest._issues[issue] = issue_state
        ingest._issue_seq = dict(data.get("issue_seq", {}))
        ingest._next_seq = data.get(
            "next_seq",
            max(ingest._issue_seq.values(), default=-1) + 1,
        )
        ingest.publication = (
            None
            if data["publication"] is None
            else _publication_from_dict(data["publication"])
        )
        ingest.receipts = [_receipt_from_dict(receipt) for receipt in data["receipts"]]
        return ingest


def _declaration_to_dict(declaration: PartitionDeclaration) -> dict[str, Any]:
    return {
        "issue": declaration.issue,
        "partition": declaration.partition,
        "version": declaration.version,
        "ready": declaration.ready,
        "members": list(declaration.members),
        "format": declaration.format.value,
        "source_url": declaration.source_url,
        "payload": declaration.payload,
    }


def _declaration_from_dict(data: dict[str, Any]) -> PartitionDeclaration:
    return PartitionDeclaration(
        issue=data["issue"],
        partition=data["partition"],
        version=data["version"],
        ready=data["ready"],
        members=tuple(data["members"]),
        format=Format(data["format"]),
        source_url=data["source_url"],
        payload=data["payload"],
    )


def _publication_to_dict(publication: Publication) -> dict[str, Any]:
    return {
        "issue": publication.issue,
        "manifest": list(publication.manifest),
        "partitions": [
            {
                "partition": part.partition,
                "version": part.version,
                "members": list(part.members),
                "representations": [
                    {"format": ref.format.value, "source_url": ref.source_url}
                    for ref in part.representations
                ],
            }
            for part in publication.partitions
        ],
    }


def _publication_from_dict(data: dict[str, Any]) -> Publication:
    return Publication(
        issue=data["issue"],
        manifest=tuple(data["manifest"]),
        partitions=tuple(
            PublishedPartition(
                partition=part["partition"],
                version=part["version"],
                members=tuple(part["members"]),
                representations=tuple(
                    RepresentationRef(
                        format=Format(ref["format"]), source_url=ref["source_url"]
                    )
                    for ref in part["representations"]
                ),
            )
            for part in data["partitions"]
        ),
    )


def _receipt_to_dict(receipt: Receipt) -> dict[str, Any]:
    return {
        "source_url": receipt.source_url,
        "format": receipt.format.value,
        "issue": receipt.issue,
        "status": receipt.status.value,
        "partitions": list(receipt.partitions),
        "conflicts": list(receipt.conflicts),
        "detail": receipt.detail,
    }


def _receipt_from_dict(data: dict[str, Any]) -> Receipt:
    return Receipt(
        source_url=data["source_url"],
        format=Format(data["format"]),
        issue=data["issue"],
        status=ReceiptStatus(data["status"]),
        partitions=tuple(data["partitions"]),
        conflicts=tuple(data["conflicts"]),
        detail=data["detail"],
    )
