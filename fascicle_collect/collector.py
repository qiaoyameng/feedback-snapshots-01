"""Ledger-driven collection with resumable, receipt-preserving state."""

from __future__ import absolute_import, division, unicode_literals

import json
import os

from dataclasses import dataclass, field
from typing import List, Optional

from .model import (
    CONFIRMED,
    PART,
    PENDING_FETCH,
    PENDING_VERIFICATION,
    classify_response,
    scan_page,
    validation_for,
)

AUDIT_LEDGER = "ledger"
AUDIT_PAGE = "page"
AUDIT_RESPONSE = "response"
AUDIT_VERDICT = "verdict"
AUDIT_RECOVERY = "recovery"


@dataclass
class Candidate:
    """One recorded discovery of a continuation link for a book."""

    book: str
    href: str
    page_url: str
    link_text: str
    registered: bool

    def to_dict(self):
        return {
            "book": self.book,
            "href": self.href,
            "page_url": self.page_url,
            "link_text": self.link_text,
            "registered": self.registered,
        }


@dataclass
class BookLedger:
    book: str
    page: int
    home_url: str
    expected_page: str
    candidates: List[Candidate] = field(default_factory=list)
    state: str = PENDING_FETCH
    confirmed_url: Optional[str] = None
    confirmed_part: Optional[dict] = None
    reason: str = ""

    def to_dict(self):
        return {
            "book": self.book,
            "page": self.page,
            "home_url": self.home_url,
            "expected_page": self.expected_page,
            "state": self.state,
            "confirmed_url": self.confirmed_url,
            "confirmed_part": self.confirmed_part,
            "reason": self.reason,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }

    @property
    def confirmed(self):
        return self.state == CONFIRMED


class Collector:
    def __init__(self, registry, transport, state=None, signing_key=None):
        self.registry = dict(registry)
        self.transport = transport
        self.state = state or {
            "schema": 1,
            "phase": "initial",
            "books": {
                book: {
                    "book": book,
                    "page": page,
                    "home_url": home_url,
                    "expected_page": "/%s/%s" % (book.lower(), page),
                    "state": PENDING_FETCH,
                    "confirmed_url": None,
                    "confirmed_part": None,
                    "reason": "",
                    "candidates": [],
                    "published": None,
                }
                for book, page, home_url in self._entries()
            },
            "audit": [],
            "publications": {},
            "requests": {},
            "recovery_requests": 0,
        }
        self.signing_key = signing_key

    def _entries(self):
        for book, spec in self.registry.items():
            if isinstance(spec, dict):
                yield book, int(spec["page"]), spec["home"]
            else:
                page, home = spec
                yield book, int(page), home

    # -- persistence --------------------------------------------------------

    def save(self, path):
        directory = os.path.dirname(os.path.abspath(path))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.state, handle, ensure_ascii=False, indent=2,
                      sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)

    @classmethod
    def load(cls, registry, transport, path, signing_key=None):
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        transport.cursors = dict(state.get("requests", {}).get("cursors", {}))
        return cls(registry, transport, state=state, signing_key=signing_key)

    # -- audit --------------------------------------------------------------

    def _audit(self, kind, **payload):
        entry = {"seq": len(self.state["audit"]) + 1, "kind": kind}
        entry.update(payload)
        self.state["audit"].append(entry)
        return entry

    def _record_request(self, url, response, purpose, classification=None):
        requests = self.state["requests"]
        slot = requests.setdefault(url, {"attempts": []})
        attempt = {
            "attempt": len(slot["attempts"]) + 1,
            "purpose": purpose,
            "fixture_id": response.fixture_id,
            "status": response.status,
            "response": response.to_dict(),
        }
        if classification is not None:
            attempt["classification"] = classification.to_dict()
        slot["attempts"].append(attempt)
        requests["cursors"] = self.transport.snapshot()
        return attempt

    # -- page discovery -----------------------------------------------------

    def _scan_home(self, book):
        entry = self.state["books"][book]
        response = self.transport.get(entry["home_url"])
        self._record_request(entry["home_url"], response, "home")
        scan = scan_page(response.body)
        self._audit(
            AUDIT_PAGE,
            book=book,
            url=entry["home_url"],
            fixture_id=response.fixture_id,
            scan=scan.to_dict(),
        )
        for link in scan.registered_links:
            if link.book == book:
                self._add_candidate(book, link.href, entry["home_url"],
                                    link.text, True)
        for link in scan.unregistered_links:
            self._audit(
                AUDIT_PAGE,
                book=book,
                url=entry["home_url"],
                unregistered_link=link.to_dict(),
                note="ignored for discovery: link carries no data-book registration",
            )
        return scan

    def _add_candidate(self, book, href, page_url, text, registered):
        entry = self.state["books"][book]
        for candidate in entry["candidates"]:
            if candidate["href"] == href:
                return
        entry["candidates"].append(
            Candidate(book, href, page_url, text, registered).to_dict()
        )

    def add_candidate(self, book, href, page_url, text, registered):
        self._add_candidate(book, href, page_url, text, registered)

    def candidates_for(self, book):
        return list(self.state["books"][book]["candidates"])

    # -- collection ---------------------------------------------------------

    def collect_initial(self):
        """First pass: scan every home, fetch each candidate once, never retry.

        A candidate URL is fetched once in the initial phase even if multiple
        books cite it.  Each response is judged only by the books it declares.
        """
        if self.state["phase"] != "initial":
            raise RuntimeError("initial collection already completed")
        self.state["phase"] = "collecting"
        for book in sorted(self.state["books"]):
            self.state["books"][book]["state"] = PENDING_FETCH
            self._scan_home(book)

        # One actual request per unique URL per run.  Several books may cite
        # the same link; they all judge the same single response, and each
        # book is covered only if that response declares it.
        fetched = {}
        for book in sorted(self.state["books"]):
            entry = self.state["books"][book]
            for candidate in entry["candidates"]:
                url = candidate["href"]
                if url not in fetched:
                    response = self.transport.get(url)
                    classification = classify_response(
                        response.status, response.body, self.signing_key
                    )
                    self._record_request(url, response, "continuation", classification)
                    fetched[url] = (response, classification)
                    self._audit(
                        AUDIT_RESPONSE,
                        url=url,
                        fixture_id=response.fixture_id,
                        classification=classification.to_dict(),
                    )
                response, classification = fetched[url]
                self._judge_candidate(book, candidate, response, classification)

        self.state["phase"] = "collected"
        self.state["requests"]["total"] = sum(
            len(slot["attempts"]) for slot in self.state["requests"].values()
            if isinstance(slot, dict) and "attempts" in slot
        )
        return self.state

    def _judge_candidate(self, book, candidate, response, classification):
        entry = self.state["books"][book]
        if entry["state"] == CONFIRMED:
            return
        declared = classification.declared_books

        if classification.kind != PART:
            entry["state"] = PENDING_FETCH
            entry["reason"] = (
                "%s at %s (%s); retryable, not a part"
                % (classification.kind, candidate["href"], response.fixture_id)
            )
            self._audit(
                AUDIT_VERDICT,
                book=book,
                url=candidate["href"],
                verdict=PENDING_FETCH,
                reason=entry["reason"],
            )
            return

        part = classification.parsed.part_for(book)
        if part is None:
            entry["state"] = PENDING_VERIFICATION
            entry["reason"] = (
                "response at %s declares %s, not %s; target unverified"
                % (candidate["href"],
                   ", ".join(declared) if declared else "nothing", book)
            )
            self._audit(
                AUDIT_VERDICT,
                book=book,
                url=candidate["href"],
                verdict=PENDING_VERIFICATION,
                declared_books=list(declared),
                reason=entry["reason"],
            )
            return

        problems = validation_for(part, entry["page"], self.signing_key)
        if problems:
            entry["state"] = PENDING_FETCH
            entry["reason"] = "; ".join(problems)
            self._audit(
                AUDIT_VERDICT,
                book=book,
                url=candidate["href"],
                verdict=PENDING_FETCH,
                declared_books=list(declared),
                reason=entry["reason"],
            )
            return

        entry["state"] = CONFIRMED
        entry["confirmed_url"] = candidate["href"]
        entry["confirmed_part"] = part.to_dict()
        entry["reason"] = ""
        if book not in self.state["publications"]:
            self.state["publications"][book] = {
                "book": book,
                "page": entry["page"],
                "url": candidate["href"],
                "fixture_id": response.fixture_id,
                "part": part.to_dict(),
                "body": response.body,
                "published_by": "initial",
            }
        self._audit(
            AUDIT_VERDICT,
            book=book,
            url=candidate["href"],
            verdict=CONFIRMED,
            declared_books=list(declared),
            reason="",
        )

    def state_of(self, book):
        return self.state["books"][book]["state"]

    def is_confirmed(self, book):
        return self.state_of(book) == CONFIRMED

    # -- recovery -----------------------------------------------------------

    def plan_recovery(self):
        """Return the recovery request sheet without mutating state."""
        plan = []
        for book in sorted(self.state["books"]):
            entry = self.state["books"][book]
            if entry["state"] == CONFIRMED:
                continue
            action = "retry_candidate" if entry["state"] == PENDING_FETCH else "verify_coverage"
            plan.append({
                "book": book,
                "state": entry["state"],
                "action": action,
                "expected_page": entry["expected_page"],
                "candidate_urls": [c["href"] for c in entry["candidates"]],
                "reason": entry["reason"],
                "publish": False,
            })
        return plan

    def resume(self):
        """Perform only the outstanding work from ``plan_recovery``.

        Confirmed books are not fetched or re-published.  Their publications
        and their recorded attempts remain byte-for-byte unchanged.
        """
        if self.state["phase"] not in ("collected", "resumed"):
            raise RuntimeError("resume requires a completed initial collection")
        if self.state["phase"] == "resumed" and not self.plan_recovery():
            return self.state
        self.state["phase"] = "resuming"
        before_publications = json.dumps(
            self.state["publications"], sort_keys=True, ensure_ascii=False
        )

        plan = self.plan_recovery()
        for request in plan:
            book = request["book"]
            entry = self.state["books"][book]
            if request["action"] == "retry_candidate":
                if not entry["candidates"]:
                    entry["state"] = PENDING_VERIFICATION
                    entry["reason"] = "no candidate link to retry"
                    self._audit(AUDIT_RECOVERY, book=book,
                                action="verify_coverage",
                                reason=entry["reason"])
                    continue
                progress = False
                for candidate in entry["candidates"]:
                    try:
                        response = self.transport.get(candidate["href"])
                    except Exception as exc:
                        self._audit(AUDIT_RECOVERY, book=book,
                                    action="retry_candidate",
                                    reason="recorded responses exhausted: %s" % exc)
                        break
                    self.state["recovery_requests"] += 1
                    classification = classify_response(
                        response.status, response.body, self.signing_key
                    )
                    self._record_request(
                        candidate["href"], response, "recovery", classification
                    )
                    self._audit(
                        AUDIT_RESPONSE,
                        url=candidate["href"],
                        fixture_id=response.fixture_id,
                        classification=classification.to_dict(),
                    )
                    self._judge_candidate(book, candidate, response, classification)
                    if entry["state"] == CONFIRMED:
                        self.state["publications"][book]["published_by"] = "recovery"
                        progress = True
                        break
                if not progress and entry["state"] == PENDING_FETCH:
                    self._audit(AUDIT_RECOVERY, book=book,
                                action="retry_candidate",
                                reason="recorded responses exhausted; still pending")
            else:
                self._audit(
                    AUDIT_RECOVERY,
                    book=book,
                    action="verify_coverage",
                    reason=entry["reason"],
                    note="no blind refetch: source-side declaration required",
                )

        if self.state["publications"] and before_publications:
            prior = json.loads(before_publications)
            for book, publication in prior.items():
                current = self.state["publications"].get(book)
                if current is not None:
                    # Preserve every field except the provenance label.
                    for key, value in publication.items():
                        if key == "published_by":
                            continue
                        current[key] = value

        self.state["phase"] = "resumed"
        self.state["requests"]["total"] = sum(
            len(slot["attempts"]) for slot in self.state["requests"].values()
            if isinstance(slot, dict) and "attempts" in slot
        )
        self._audit(AUDIT_RECOVERY, plan=plan)
        return self.state

    # -- rendering ----------------------------------------------------------

    def summary(self):
        return {
            "phase": self.state["phase"],
            "books": {book: entry["state"] for book, entry in
                      self.state["books"].items()},
            "published": sorted(self.state["publications"]),
            "request_total": self.state.get("requests", {}).get("total", 0),
            "recovery_plan": self.plan_recovery(),
        }


def collect(registry, transport, signing_key=None):
    collector = Collector(registry, transport, signing_key=signing_key)
    collector.collect_initial()
    return collector


def plan_recovery(collector):
    return collector.plan_recovery()
