from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from parsel.catalog.model import (
    BranchSpec,
    BranchStatus,
    FetchFailedError,
    FetchOutcome,
    Gap,
    IssueIndex,
    PageMeta,
    RefetchPlan,
    RequestTicket,
    canonical_request,
    request_key,
)
from parsel.catalog.parsing import parse_index, parse_page

if TYPE_CHECKING:
    import sqlite3

    from parsel.catalog.store import CatalogStore

Fetcher = Callable[[RequestTicket], FetchOutcome]


def urllib_fetcher(ticket: RequestTicket) -> FetchOutcome:
    """Default blocking fetcher; tests inject an offline one."""
    target = canonical_request(ticket.url, ticket.params)
    if not target.startswith(("http://", "https://")):
        return FetchOutcome(ok=False, error=f"refused non-HTTP scheme: {target}")
    request = UrlRequest(  # noqa: S310
        target,
        headers={"User-Agent": "parsel-catalog/1.0"},
    )
    try:
        with urlopen(request, timeout=30) as response:  # noqa: S310
            body = response.read()
            return FetchOutcome(
                ok=True,
                body=body,
                status=getattr(response, "status", 200),
                content_type=response.headers.get("Content-Type"),
            )
    except HTTPError as exc:
        return FetchOutcome(ok=False, status=exc.code, error=str(exc))
    except URLError as exc:
        return FetchOutcome(ok=False, error=str(exc.reason))


class Collector:
    """Drives catalog collection over a durable :class:`CatalogStore`.

    A single actual request is issued for a request key even when several
    catalogs reference it; each catalog then interprets the stored bytes with
    its own columns, pagination parameter and issue.
    """

    def __init__(
        self,
        store: CatalogStore,
        specs: dict[str, object],
        fetcher: Fetcher | None = None,
        *,
        max_attempts: int = 3,
        max_pages_per_branch: int = 1000,
    ) -> None:
        self.store = store
        self.specs = specs
        self.fetcher = fetcher or urllib_fetcher
        self.max_attempts = max_attempts
        self.max_pages_per_branch = max_pages_per_branch

    def _spec(self, catalog: str):
        try:
            return self.specs[catalog]
        except KeyError as exc:
            raise KeyError(f"no CatalogSpec registered for {catalog!r}") from exc

    # ------------------------------------------------------------------ index
    def fetch_index(
        self,
        catalog: str,
        issue: str,
        index_url: str,
        params: dict[str, str] | None = None,
    ) -> IssueIndex:
        spec = self._spec(catalog)
        ticket = self.store.issue_ticket(
            catalog,
            issue,
            branch_id="index",
            url=index_url,
            params=params or {},
            attempt=1,
            kind="start",
        )
        page = self._ensure_response(ticket)
        body = self.store.response_body(page.request_key)
        parsed = parse_index(body, page.content_type, page.url, issue, spec)
        self.store.declare_issue(
            catalog,
            issue,
            index_request_key=page.request_key,
            index_hash=page.body_hash,
            branches=parsed.branches,
        )
        return parsed

    def reuse_plan(self, branches: list[BranchSpec]) -> RefetchPlan:
        return self.store.reuse_plan(branches)

    # ------------------------------------------------------------------ fetching
    def _ensure_response(self, ticket: RequestTicket) -> PageMeta:
        cached = self.store.get_response(ticket.request_key)
        if cached is not None:
            row = self.store.get_ticket(ticket.ticket_id)
            if row is not None and row["status"] == "issued":
                self.store.save_response(
                    ticket,
                    FetchOutcome(
                        ok=True,
                        body=self.store.response_body(ticket.request_key),
                        status=cached["status"],
                        content_type=cached["content_type"],
                    ),
                )
            return PageMeta(
                body_hash=cached["body_hash"],
                request_key=cached["request_key"],
                url=cached["url"],
                params=json.loads(cached["params_json"]),
                status=cached["status"],
                content_type=cached["content_type"],
                raw_path=cached["raw_path"],
            )

        outcome = self.fetcher(ticket)
        if not outcome.ok or outcome.status >= 400:
            self.store.fail_ticket(
                ticket.ticket_id, outcome.error or f"HTTP {outcome.status}"
            )
            raise FetchFailedError(ticket, outcome)
        return self.store.save_response(ticket, outcome)

    def issue_retry(self, ticket_id: str) -> RequestTicket:
        """Open a retry ticket without fetching, so its response can arrive
        later; the original issue pinning is copied onto the retry."""
        row = self.store.get_ticket(ticket_id)
        if row is None:
            raise KeyError(ticket_id)
        return self.store.issue_ticket(
            row["catalog"],
            row["issue"],
            row["branch_id"],
            row["url"],
            json.loads(row["params_json"]),
            attempt=row["attempt"] + 1,
            kind="retry",
        )

    def deliver(self, ticket: RequestTicket, outcome: FetchOutcome) -> PageMeta:
        """Accept an externally produced response for an issued ticket."""
        return self.store.save_response(ticket, outcome)

    def retry(self, ticket_id: str) -> PageMeta:
        """Re-issue one in-flight ticket; the issue pinning stays intact."""
        row = self.store.get_ticket(ticket_id)
        if row is None:
            raise KeyError(ticket_id)
        attempt = row["attempt"] + 1
        ticket = self.store.issue_ticket(
            row["catalog"],
            row["issue"],
            row["branch_id"],
            row["url"],
            json.loads(row["params_json"]),
            attempt=attempt,
            kind="retry",
        )
        return self._ensure_response(ticket)

    def resume_inflight(self, catalog: str, issue: str) -> dict[str, list[str]]:
        """Settle tickets still marked issued, e.g. after a crash.

        Late retries stay bound to the issue they were issued for and may only
        supplement that issue; a superseded issue never writes into the new one.
        """
        settled: list[str] = []
        failed: list[str] = []
        for row in self.store.open_tickets(catalog, issue):
            try:
                self.retry(row["ticket_id"])
                settled.append(row["ticket_id"])
            except FetchFailedError:
                failed.append(row["ticket_id"])
        return {"settled": settled, "failed": failed}

    # ------------------------------------------------------------------ interpretation
    def interpret_stored(
        self,
        catalog: str,
        issue: str,
        branch: BranchSpec,
        request_ref: str,
    ) -> tuple[PageMeta, object]:
        """(Re-)interpret stored bytes through this catalog's own rules."""
        row = self.store.get_response(request_ref)
        if row is None:
            raise KeyError(request_ref)
        page = PageMeta(
            body_hash=row["body_hash"],
            request_key=row["request_key"],
            url=row["url"],
            params=json.loads(row["params_json"]),
            status=row["status"],
            content_type=row["content_type"],
            raw_path=row["raw_path"],
        )
        body = self.store.response_body(request_ref)
        interpretation = parse_page(
            body, page.content_type, page.url, self._spec(catalog), branch
        )
        return page, interpretation

    def _record_interpretation(
        self,
        catalog: str,
        issue: str,
        branch: BranchSpec,
        page: PageMeta,
        interpretation,
    ) -> None:
        spec = self._spec(catalog)
        self.store.mark_visit(catalog, issue, branch.branch_id, page)
        self.store.record_products(
            catalog,
            issue,
            branch.branch_id,
            page,
            interpretation.products,
            rule={
                "product_xpath": spec.product_xpath,
                "column": spec.column,
                "face": branch.face,
            },
        )
        self.store.record_successor(
            catalog,
            issue,
            branch.branch_id,
            page,
            interpretation.successor_url,
            rule=spec.successor_xpath,
        )

    # ------------------------------------------------------------------ walking
    def _stored_successor(
        self, catalog: str, issue: str, branch_id: str, request_ref: str
    ) -> str | None:
        visit = self.store.conn.execute(
            "SELECT body_hash FROM visits WHERE catalog=? AND issue=? "
            "AND branch_id=? AND request_key=?",
            (catalog, issue, branch_id, request_ref),
        ).fetchone()
        if visit is None:
            return None
        edge = self.store.conn.execute(
            "SELECT successor_url FROM edges WHERE catalog=? AND issue=? "
            "AND branch_id=? AND source_hash=?",
            (catalog, issue, branch_id, visit["body_hash"]),
        ).fetchone()
        return None if edge is None else edge["successor_url"]

    def walk_branch(self, catalog: str, issue: str, branch: BranchSpec) -> BranchStatus:
        spec = self._spec(catalog)
        seen = {
            row["request_key"]
            for row in self.store.conn.execute(
                "SELECT request_key FROM visits WHERE catalog=? AND issue=? "
                "AND branch_id=?",
                (catalog, issue, branch.branch_id),
            )
        }
        seen_hashes = {
            row["body_hash"]
            for row in self.store.conn.execute(
                "SELECT body_hash FROM visits WHERE catalog=? AND issue=? "
                "AND branch_id=?",
                (catalog, issue, branch.branch_id),
            )
        }
        chain: list[str] = []
        url = branch.url
        params = dict(branch.params)
        steps = 0
        while True:
            steps += 1
            if steps > self.max_pages_per_branch:
                self.store.set_branch_status(
                    catalog,
                    issue,
                    branch.branch_id,
                    BranchStatus.DEAD,
                    detail=f"page budget {self.max_pages_per_branch} exhausted",
                )
                return BranchStatus.DEAD

            key = request_key(url, params)
            if key in chain:
                self.store.set_branch_status(
                    catalog,
                    issue,
                    branch.branch_id,
                    BranchStatus.CYCLE,
                    detail="recorded successor chain loops back on itself",
                )
                self._note_gap_chain(catalog, issue, branch, chain)
                return BranchStatus.CYCLE
            if key in seen:
                # Resume path: follow the already recorded edge instead of
                # re-requesting or misreading stored progress as a cycle.
                successor = self._stored_successor(
                    catalog, issue, branch.branch_id, key
                )
                if successor is None:
                    cached_page = self._cached_page(key)
                    if cached_page is not None:
                        interpretation = parse_page(
                            self.store.response_body(key),
                            cached_page.content_type,
                            cached_page.url,
                            spec,
                            branch,
                        )
                        self._record_interpretation(
                            catalog, issue, branch, cached_page, interpretation
                        )
                        successor = interpretation.successor_url
                    else:
                        self.store.set_branch_status(
                            catalog,
                            issue,
                            branch.branch_id,
                            BranchStatus.AWAITING,
                            detail=f"visited {key} has no stored response",
                        )
                        return BranchStatus.AWAITING
                chain.append(key)
                if successor is None:
                    self.store.set_branch_status(
                        catalog,
                        issue,
                        branch.branch_id,
                        BranchStatus.TERMINATED,
                        detail="page declares no successor",
                    )
                    return BranchStatus.TERMINATED
                url, params = successor, {}
                continue

            chain.append(key)
            ticket = self.store.issue_ticket(
                catalog,
                issue,
                branch.branch_id,
                url,
                params,
                attempt=1,
                kind="successor" if steps > 1 else "start",
            )
            try:
                page = self._ensure_response(ticket)
            except FetchFailedError as exc:
                self.store.set_branch_status(
                    catalog,
                    issue,
                    branch.branch_id,
                    BranchStatus.AWAITING,
                    detail=(
                        f"attempt {ticket.attempt} failed for {key}: "
                        f"{exc.outcome.error or exc.outcome.status}; "
                        "retry ticket remains open"
                    ),
                )
                return BranchStatus.AWAITING

            if page.body_hash in seen_hashes:
                # The same bytes reappearing through another URL is a real loop.
                chain.append(key)
                self.store.set_branch_status(
                    catalog,
                    issue,
                    branch.branch_id,
                    BranchStatus.CYCLE,
                    detail=(
                        "successor chain returns bytes "
                        f"{page.body_hash[:12]} already seen in this branch"
                    ),
                )
                self._note_gap_chain(catalog, issue, branch, chain)
                return BranchStatus.CYCLE

            interpretation = parse_page(
                self.store.response_body(page.request_key),
                page.content_type,
                page.url,
                spec,
                branch,
            )
            if steps == 1 and not interpretation.face_present:
                self._record_interpretation(
                    catalog, issue, branch, page, interpretation
                )
                self.store.set_branch_status(
                    catalog,
                    issue,
                    branch.branch_id,
                    BranchStatus.MISSING,
                    detail=f"declared face {branch.face!r} absent on {page.url}",
                )
                return BranchStatus.MISSING
            self._record_interpretation(catalog, issue, branch, page, interpretation)
            seen.add(key)
            seen_hashes.add(page.body_hash)

            if not interpretation.successor_url:
                self.store.set_branch_status(
                    catalog,
                    issue,
                    branch.branch_id,
                    BranchStatus.TERMINATED,
                    detail="page declares no successor",
                )
                return BranchStatus.TERMINATED

            url = interpretation.successor_url
            params = {}

    def _cached_page(self, request_ref: str) -> PageMeta | None:
        row = self.store.get_response(request_ref)
        if row is None:
            return None
        return PageMeta(
            body_hash=row["body_hash"],
            request_key=row["request_key"],
            url=row["url"],
            params=json.loads(row["params_json"]),
            status=row["status"],
            content_type=row["content_type"],
            raw_path=row["raw_path"],
        )

    def _note_gap_chain(
        self,
        catalog: str,
        issue: str,
        branch: BranchSpec,
        chain: list[str],
    ) -> None:
        self.store.journal(
            "gap",
            {
                "kind": "cycle",
                "catalog": catalog,
                "issue": issue,
                "branch_id": branch.branch_id,
                "chain": chain,
            },
        )

    def collect(
        self,
        catalog: str,
        issue: str,
        branches: list[BranchSpec] | None = None,
    ) -> dict[str, BranchStatus]:
        if branches is None:
            rows = self.store.get_branches(catalog, issue)
            branches = [_branch_from_row(row) for row in rows]
        closed = {
            row["branch_id"]: BranchStatus(row["status"])
            for row in self.store.get_branches(catalog, issue)
        }
        statuses: dict[str, BranchStatus] = {}
        for branch in branches:
            prior = closed.get(branch.branch_id)
            if prior in (
                BranchStatus.TERMINATED,
                BranchStatus.CYCLE,
                BranchStatus.DEAD,
                BranchStatus.MISSING,
            ):
                statuses[branch.branch_id] = prior
                continue
            statuses[branch.branch_id] = self.walk_branch(catalog, issue, branch)
        return statuses

    # ------------------------------------------------------------------ recovery
    def resume(self, catalog: str, issue: str) -> dict[str, object]:
        """Continue after a crash without duplicating any stored line."""
        inflight = self.resume_inflight(catalog, issue)
        replayed: list[str] = []
        for item in self.store.pending_interpretations(catalog, issue):
            rows = self.store.get_branches(catalog, issue)
            branch_row = next(
                row for row in rows if row["branch_id"] == item["branch_id"]
            )
            branch = _branch_from_row(branch_row)
            page, interpretation = self.interpret_stored(
                catalog, issue, branch, item["request_key"]
            )
            self._record_interpretation(catalog, issue, branch, page, interpretation)
            replayed.append(item["request_key"])

        statuses = self.collect(catalog, issue)
        gaps = self.store.gaps(catalog, issue)
        return {
            "inflight": inflight,
            "replayed": replayed,
            "statuses": {k: v.value for k, v in statuses.items()},
            "gaps": [gap.__dict__ for gap in gaps],
            "complete": not gaps,
        }

    def gaps(self, catalog: str, issue: str) -> list[Gap]:
        return self.store.gaps(catalog, issue)

    def mark_dead(self, catalog: str, issue: str, branch_id: str, detail: str) -> None:
        """Record a successor as definitively invalid after retries run out."""
        self.store.set_branch_status(
            catalog, issue, branch_id, BranchStatus.DEAD, detail=detail
        )

    def publish(self, catalog: str, issue: str):
        return self.store.publish(catalog, issue)


def _branch_from_row(row: sqlite3.Row) -> BranchSpec:
    return BranchSpec(
        branch_id=row["branch_id"],
        column=row["column_name"],
        url=row["url"],
        params=json.loads(row["params_json"]),
        face=row["face"],
    )
