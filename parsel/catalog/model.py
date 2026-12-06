from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class BranchStatus(enum.Enum):
    """Lifecycle of one declared branch inside a catalog issue."""

    OPEN = "open"
    AWAITING = "awaiting_retry"
    TERMINATED = "terminated"
    CYCLE = "cycle"
    DEAD = "dead_successor"
    MISSING = "missing_face"


GAP_STATUSES = frozenset({BranchStatus.CYCLE, BranchStatus.DEAD, BranchStatus.MISSING})
BLOCKED_STATUSES = frozenset(
    {
        BranchStatus.OPEN,
        BranchStatus.AWAITING,
        BranchStatus.CYCLE,
        BranchStatus.DEAD,
        BranchStatus.MISSING,
    }
)


def canonical_request(url: str, params: Mapping[str, str] | None = None) -> str:
    """Return a stable URL with merged, sorted query parameters."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if params:
        query.update(params)
    encoded = urlencode(sorted(query.items()))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, encoded, ""))


def request_key(url: str, params: Mapping[str, str] | None = None) -> str:
    """Identity of an actual HTTP request; params are part of the identity."""
    return f"GET {canonical_request(url, params)}"


def fingerprint(value: str) -> str:
    """Short stable fingerprint used inside ids and file names."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def params_fingerprint(params: Mapping[str, str]) -> str:
    return fingerprint(urlencode(sorted(params.items())))[:16]


def make_branch_id(column: str, url: str, params: Mapping[str, str]) -> str:
    return "b_" + fingerprint(f"{column}|{request_key(url, params)}")[:12]


@dataclass(frozen=True)
class CatalogSpec:
    """Per-catalog extraction rules.

    Two catalogs may read the same bytes through different specs: each keeps
    its own column, pagination parameter and successor interpretation.
    """

    name: str
    column: str
    index_branch_xpath: str
    product_xpath: str
    field_queries: Mapping[str, str]
    successor_xpath: str
    sku_field: str
    successor_param: str = "page"
    face_xpath: str | None = None
    media: str | None = None  # "html" / "xml", None means sniff


@dataclass(frozen=True)
class BranchSpec:
    """A declared branch (column face + pagination parameters) of an issue."""

    branch_id: str
    column: str
    url: str
    params: Mapping[str, str]
    face: str

    @classmethod
    def declare(
        cls, column: str, url: str, params: Mapping[str, str], face: str
    ) -> BranchSpec:
        return cls(
            branch_id=make_branch_id(column, url, params),
            column=column,
            url=url,
            params=dict(params),
            face=face,
        )

    @property
    def request_key(self) -> str:
        return request_key(self.url, self.params)


@dataclass(frozen=True)
class IssueIndex:
    catalog: str
    issue: str
    branches: Sequence[BranchSpec]


@dataclass(frozen=True)
class RequestTicket:
    """A routed fetch attempt; the issue is pinned so late retries cannot
    leak into a newer issue."""

    ticket_id: str
    catalog: str
    issue: str
    branch_id: str
    request_key: str
    url: str
    params: Mapping[str, str]
    attempt: int
    kind: str  # "start" | "successor" | "retry"


@dataclass(frozen=True)
class FetchOutcome:
    ok: bool
    body: bytes = b""
    status: int = 0
    content_type: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class Product:
    sku: str
    position: int
    fields: Mapping[str, str]


@dataclass(frozen=True)
class PageInterpretation:
    products: Sequence[Product]
    successor_url: str | None
    face_present: bool


@dataclass(frozen=True)
class PageMeta:
    body_hash: str
    request_key: str
    url: str
    params: Mapping[str, str]
    status: int
    content_type: str | None
    raw_path: str
    contexts: Sequence[str] = field(default_factory=tuple)
    received_at: str = ""


@dataclass(frozen=True)
class ProductRecord:
    record_id: str
    catalog: str
    issue: str
    branch_id: str
    sku: str
    position: int
    fields: Mapping[str, str]
    page_hash: str
    url: str
    raw_path: str
    rule: Mapping[str, str]
    received_at: str


@dataclass(frozen=True)
class SuccessorEdge:
    edge_key: str
    catalog: str
    issue: str
    branch_id: str
    source_hash: str
    source_url: str
    successor_url: str | None
    successor_key: str | None
    params_fingerprint: str
    rule: str
    recorded_at: str


@dataclass(frozen=True)
class Gap:
    kind: str  # "cycle" | "dead_successor" | "missing_face" | "unfinished"
    catalog: str
    issue: str
    branch_id: str
    url: str | None
    detail: str
    chain: Sequence[str] = field(default_factory=tuple)


@dataclass(frozen=True)
class PlannedBranch:
    branch: BranchSpec
    request_key: str
    reason: str
    matched_hash: str | None


@dataclass(frozen=True)
class RefetchPlan:
    reusable: Sequence[PlannedBranch]
    refetch: Sequence[PlannedBranch]


@dataclass(frozen=True)
class Manifest:
    catalog: str
    issue: str
    published_at: str
    branches: Sequence[Mapping[str, object]]
    record_count: int
    record_ids: Sequence[str]
    records_sha256: str
    pages: Sequence[str]


class IncompleteListError(RuntimeError):
    """Raised when an issue cannot be published as a completed list."""

    def __init__(self, catalog: str, issue: str, gaps: Sequence[Gap]) -> None:
        self.catalog = catalog
        self.issue = issue
        self.gaps = tuple(gaps)
        detail = "; ".join(f"{g.kind}@{g.branch_id}:{g.detail}" for g in gaps)
        super().__init__(f"{catalog}/{issue} is not complete: {detail}")


class FetchFailedError(RuntimeError):
    """A fetch attempt failed; the ticket is kept for a later retry."""

    def __init__(self, ticket: RequestTicket, outcome: FetchOutcome) -> None:
        self.ticket = ticket
        self.outcome = outcome
        super().__init__(
            f"fetch failed for {ticket.request_key}: {outcome.error or outcome.status}"
        )
