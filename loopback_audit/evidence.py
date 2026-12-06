"""Evidence model and association reasoner for the handover audit.

The night shift left three kinds of degraded evidence:

* request tokens whose address is only partially known (a cursor with the
  region stripped, plus an earliest-possible time window);
* response summaries / downstream receipts, some with identical product rows
  and therefore ambiguous, one explicitly east-only and late, one explicitly
  shareable;
* Parsel-verified page identities from the loopback double, which decide the
  real successors (never the cursor literal).

The reasoner enumerates interpretations of the ambiguous token, applies the
hard constraints (receipt not before request; one response binds only its own
request or a request the compatibility table explicitly allows sharing with),
and classifies every required page as definitely missing, missing only in
some interpretations, or covered.
"""

from __future__ import annotations

from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Ground truth, independently re-derived by Parsel in run_audit.py.
# ---------------------------------------------------------------------------

REQUIRED_PAGES = {
    "east": [("east", 0), ("east", 17)],
    "west": [("west", 0), ("west", 17), ("west", 18)],
}


@dataclass(frozen=True)
class PageSpec:
    region: str
    cursor: int
    kind: str  # "xml" | "html"
    row_count: int
    sample_rows: tuple[str, ...]
    successor_cursor: int | None

    @property
    def request_expr(self) -> str:
        if self.cursor == 0:
            return f"GET /{self.region}"
        return f"GET /{self.region}/page?cursor={self.cursor}"

    @property
    def parser_expr(self) -> str:
        if self.kind == "xml":
            return "xml://next/@href"
        return "html:form.pager[action]+input[cursor]"


GROUND_TRUTH = {
    ("east", 0): PageSpec("east", 0, "xml", 3, ("SKU-SAME-001",) * 3, 17),
    ("east", 17): PageSpec("east", 17, "xml", 2, ("SKU-EAST-17-A", "SKU-EAST-17-B"), None),
    ("west", 0): PageSpec("west", 0, "html", 3, ("SKU-SAME-001",) * 3, 17),
    ("west", 17): PageSpec("west", 17, "html", 0, (), 18),
    ("west", 18): PageSpec("west", 18, "html", 2, ("SKU-WEST-18-A", "SKU-WEST-18-B"), None),
}


# ---------------------------------------------------------------------------
# Handover evidence
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequestToken:
    token: str
    known_address: str  # known part of the request address
    earliest: float  # earliest possible request time
    region: str | None  # None => association record lost
    cursor: int | None

    @property
    def ambiguous(self) -> bool:
        return self.region is None


@dataclass(frozen=True)
class Receipt:
    token: str
    at: float  # receipt time
    kind: str | None  # xml | html | None (partial summary may omit it)
    row_count: int | None
    sample_rows: tuple[str, ...]
    region: str | None  # None => not stated
    shareable: bool = False
    note: str = ""


def scenario_a_requests() -> list[RequestToken]:
    """Mixed east/west log; the receiver thread lost one association record."""
    return [
        RequestToken("Q-E0", "GET /east", 5, "east", 0),
        RequestToken("Q-W0", "GET /west", 6, "west", 0),
        RequestToken("Q-W17a", "GET /west/page?cursor=17", 10, "west", 17),
        RequestToken("Q-W17b", "GET /west/page?cursor=17", 20, "west", 17),
        # Region stripped by the lost association record. Earliest time 40 is
        # later than receipt R1 (t=30), so R1 can never bind this token.
        RequestToken("Q-U17", "GET <region lost>/page?cursor=17", 40, None, 17),
    ]


def scenario_a_receipts() -> list[Receipt]:
    return [
        # Partial, identical-row summary: both entry pages show exactly these
        # three identical SKUs, so the region cannot be told from the summary.
        Receipt(
            "R1",
            at=30,
            kind=None,
            row_count=3,
            sample_rows=("SKU-SAME-001",) * 3,
            region=None,
            note="partial summary, identical rows on east0 and west0",
        ),
        # Late receipt that can only belong to east 17.
        Receipt(
            "R2",
            at=50,
            kind="xml",
            row_count=2,
            sample_rows=("SKU-EAST-17-A", "SKU-EAST-17-B"),
            region="east",
            note="east-only late receipt",
        ),
        # Shareable receipt: west 17 requested twice with identical expression;
        # one actual response may cover both requests.
        Receipt(
            "R3",
            at=15,
            kind="html",
            row_count=0,
            sample_rows=(),
            region="west",
            shareable=True,
            note="empty listing, pager successor cursor=18; shared across Q-W17a/b",
        ),
    ]


# ---------------------------------------------------------------------------
# Compatibility table: sharing requires BOTH expressions to be proven equal.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompatResult:
    compatible: bool
    reason: str


def compatibility(source: PageSpec, target_request: RequestToken) -> CompatResult:
    """Can one actual response to `source` also satisfy `target_request`?"""
    target = GROUND_TRUTH.get((target_request.region or source.region, target_request.cursor or 0))
    if target_request.region is None:
        return CompatResult(False, "target region unknown: sharing cannot be proven")
    if target is None:
        return CompatResult(False, "target page not in verified ground truth")
    if source.request_expr != target.request_expr:
        return CompatResult(
            False,
            f"request expression differs: {source.request_expr} != {target.request_expr}",
        )
    if source.parser_expr != target.parser_expr:
        return CompatResult(
            False,
            f"parser expression differs: {source.parser_expr} != {target.parser_expr}",
        )
    return CompatResult(True, "identical request and parser expressions, same body shape")


# ---------------------------------------------------------------------------
# Receipt <-> page matching
# ---------------------------------------------------------------------------


def receipt_matches_page(receipt: Receipt, page: PageSpec) -> bool:
    if receipt.region is not None and receipt.region != page.region:
        return False
    if receipt.kind is not None and receipt.kind != page.kind:
        return False
    if receipt.row_count is not None and receipt.row_count != page.row_count:
        return False
    if receipt.sample_rows and not all(sku in page.sample_rows for sku in receipt.sample_rows):
        return False
    return True


# ---------------------------------------------------------------------------
# Reasoner
# ---------------------------------------------------------------------------


@dataclass
class Interpretation:
    name: str
    assignment: dict[str, tuple[str, int]]  # request token -> page key
    consistent: bool
    violations: list[str] = field(default_factory=list)
    covered_pages: set[tuple[str, int]] = field(default_factory=set)
    missing_pages: set[tuple[str, int]] = field(default_factory=set)
    bindings: list[str] = field(default_factory=list)


def _candidate_pages(token: RequestToken) -> list[PageSpec]:
    pages = list(GROUND_TRUTH.values())
    if token.region is not None:
        pages = [p for p in pages if p.region == token.region]
    if token.cursor is not None:
        pages = [p for p in pages if p.cursor == token.cursor]
    return pages


def reason(
    requests: list[RequestToken],
    receipts: list[Receipt],
    definitive_source: dict[str, tuple[str, int]] | None = None,
) -> list[Interpretation]:
    definitive_source = definitive_source or {}
    interpretations: list[Interpretation] = []

    ambiguous = [t for t in requests if t.ambiguous]
    # Only one ambiguous token in the constructed evidence, but enumerate
    # generally over its verified candidates.
    options: list[dict[str, tuple[str, int]]] = [{}]
    for token in ambiguous:
        new_options = []
        for option in options:
            for page in _candidate_pages(token):
                new_options.append({**option, token.token: (page.region, page.cursor)})
        options = new_options or options

    for idx, option in enumerate(options, start=1):
        assignment: dict[str, tuple[str, int]] = {}
        for token in requests:
            if token.ambiguous:
                assignment[token.token] = option[token.token]
            else:
                assignment[token.token] = (token.region, token.cursor)
        interp = Interpretation(
            name=f"I{idx}: " + ", ".join(f"{k}->{v[0]}:{v[1]}" for k, v in option.items())
            if option
            else "I1: no ambiguous tokens",
            assignment=assignment,
            consistent=True,
        )

        # A definitive source (full server-side request log) pins the token.
        for tok, page_key in definitive_source.items():
            if assignment.get(tok) != page_key:
                interp.consistent = False
                interp.violations.append(
                    f"definitive source pins {tok} to {page_key}, got {assignment.get(tok)}"
                )

        # Time + summary constraints for every receipt.
        for receipt in receipts:
            possible = []
            for token in requests:
                page_key = assignment[token.token]
                page = GROUND_TRUTH[page_key]
                if receipt.at < token.earliest:
                    continue  # receipt cannot predate the actual request
                if not receipt_matches_page(receipt, page):
                    continue
                if token.region is not None and token.region != page.region:
                    continue
                possible.append((token, page))
            if not possible:
                interp.consistent = False
                interp.violations.append(
                    f"{receipt.token} (t={receipt.at}) has no request that can produce it"
                )
                continue
            token, page = possible[0]
            interp.bindings.append(
                f"{receipt.token} -> {token.token} -> {page.request_expr}"
                + (" [shared response]" if receipt.shareable else "")
            )
            # Shareable receipt may cover every request with a proven-compatible
            # expression; otherwise one response binds only its own request.
            interp.covered_pages.add((page.region, page.cursor))
            if receipt.shareable:
                for other in requests:
                    other_key = assignment[other.token]
                    other_page = GROUND_TRUTH[other_key]
                    compat = compatibility(page, other)
                    if compat.compatible and (other_page.region, other_page.cursor) != (
                        page.region,
                        page.cursor,
                    ):
                        interp.covered_pages.add((other_page.region, other_page.cursor))
                        interp.bindings.append(
                            f"{receipt.token} shared -> {other.token} ({compat.reason})"
                        )

        # Every request that was actually made also evidences its own page,
        # even without a receipt (request log is itself evidence of fetching).
        for token in requests:
            interp.covered_pages.add(assignment[token.token])

        required = {key for keys in REQUIRED_PAGES.values() for key in keys}
        interp.missing_pages = required - interp.covered_pages
        interpretations.append(interp)
    return interpretations


def classify_missing(interpretations: list[Interpretation]):
    """Return (definite, partial, consistent, inconsistent).

    definite  = pages missing in EVERY interpretation (even impossible ones);
    partial   = pages missing in some interpretation but not all;
    the last two elements partition the interpretations by consistency.
    """
    if not interpretations:
        return set(), set(), [], []
    consistent = [i for i in interpretations if i.consistent]
    inconsistent = [i for i in interpretations if not i.consistent]
    definite = set.intersection(*(i.missing_pages for i in interpretations))
    union = set.union(*(i.missing_pages for i in interpretations))
    partial = union - definite
    return definite, partial, consistent, inconsistent


def isolation_audit(requests: list[RequestToken], receipts: list[Receipt]) -> list[str]:
    """Audit one dimension at a time.

    Binding a token by its cursor alone, or a receipt by its time window alone,
    each produces a catalog that can never be complete. The lines below make
    those dead ends explicit before whole-association inference is allowed.
    """
    lines: list[str] = []
    for token in requests:
        candidates = _candidate_pages(token)
        if token.ambiguous:
            rendered = ", ".join(f"{p.region}:{p.cursor}({p.kind})" for p in candidates)
            lines.append(
                f"{token.token} isolated: cursor={token.cursor} fits {rendered}; "
                "choosing west:17 leaves east:17 with no request -> east can never complete"
            )
        else:
            page = GROUND_TRUTH[(token.region, token.cursor)]
            lines.append(f"{token.token} isolated: uniquely {page.request_expr}")
    for receipt in receipts:
        eligible = []
        for token in requests:
            if receipt.at < token.earliest or token.region is None:
                continue
            page = GROUND_TRUTH[(token.region, token.cursor)]
            if receipt_matches_page(receipt, page):
                eligible.append(token.token)
        lines.append(
            f"{receipt.token} (t={receipt.at}) time-window alone: eligible known-region tokens = {eligible}; "
            "the ambiguous token's earliest time excludes any earlier receipt"
        )
    return lines


def scenario_b_requests() -> list[RequestToken]:
    """Homomorphic batch: repeated confirms and same-page resends."""
    return [
        RequestToken("B-E0", "GET /east", 100, "east", 0),
        RequestToken("B-W0", "GET /west", 101, "west", 0),
        RequestToken("B-W17-1", "GET /west/page?cursor=17", 110, "west", 17),
        RequestToken("B-W17-2", "GET /west/page?cursor=17", 112, "west", 17),
        RequestToken("B-W17-3", "GET /west/page?cursor=17", 114, "west", 17),
        RequestToken("B-U17", "GET <region lost>/page?cursor=17", 140, None, 17),
    ]


def scenario_b_receipts() -> list[Receipt]:
    same = ("SKU-SAME-001",) * 3
    return [
        Receipt("B-R1a", 105, None, 3, same, None, note="confirm resend of entry summary"),
        Receipt("B-R1b", 106, None, 3, same, None, note="confirm resend of entry summary"),
        Receipt("B-R3a", 111, "html", 0, (), "west", True, "partial receipt, west17 empty"),
        Receipt("B-R3b", 113, "html", 0, (), "west", True, "same-page resend"),
        Receipt("B-R3c", 115, "html", 0, (), "west", True, "same-page resend"),
        Receipt(
            "B-R2",
            150,
            "xml",
            2,
            ("SKU-EAST-17-A", "SKU-EAST-17-B"),
            "east",
            note="east-only late receipt, single non-resend page",
        ),
    ]


def literal_cursor_reconstruction(requests: list[RequestToken]) -> Interpretation:
    """The forbidden method: bind by cursor literal and share across regions."""
    interp = Interpretation(
        name="LITERAL: bind every cursor=17 to the first fetched 17 response",
        assignment={},
        consistent=True,
    )
    for token in requests:
        interp.assignment[token.token] = (
            token.region or "west",
            token.cursor if token.cursor is not None else 0,
        )
    west17 = GROUND_TRUTH[("west", 17)]
    # The literal method would let the ambiguous token reuse the west:17 HTML
    # response for the east:17 XML page because the cursor matches.
    fake_east = RequestToken("Q-U17", "GET /east/page?cursor=17", 40, "east", 17)
    compat = compatibility(west17, fake_east)
    interp.violations.append(
        f"would share west:17 HTML response onto east:17 XML page: {compat.reason}"
    )
    interp.consistent = False
    # What the literal method claims to have covered (the over-bind includes east:17).
    interp.covered_pages = {("east", 0), ("west", 0), ("west", 17), ("east", 17)}
    interp.missing_pages = {
        key for keys in REQUIRED_PAGES.values() for key in keys
    } - interp.covered_pages
    return interp
