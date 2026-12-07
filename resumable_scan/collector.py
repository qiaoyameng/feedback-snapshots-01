"""Resumable keyset scanner for the GitLab project listing.

Protocol
--------
* Projects are collected from python-gitlab ordered by ascending numeric id
  (``order_by=id&sort=asc``) using keyset pagination (``id_after``).
* At the start of every round the highest currently visible id is captured
  (``order_by=id&sort=desc&per_page=1``) and persisted as ``upper_bound``.
  The round never books ids above it: projects created after the round
  started are left for the next round.
* Durable state lives in ``state.json`` and is rewritten atomically after
  every mutation, so a process may die at any point:

  - ``page_cursor``: keyset cursor, advanced only after a *whole page* has
    been confirmed.  It is the only resume point.  Link ``next`` URLs are
    followed inside a single process run but are never persisted: after a
    restart they may be expired and must not be used to skip unconfirmed
    projects.  A restart therefore re-scans from ``page_cursor`` and
    re-reads already confirmed ids, which are de-duplicated.
  - ``confirmed``: ids whose project payload was stored and confirmed.
  - ``observed_pending``: ids actually read from the wire but not yet
    confirmed.  Only these ids may ever receive an ``absent`` receipt, and
    only after a direct ``GET /projects/<id>`` proves invisibility (404).
    Ids never observed (gaps in the id space) get no receipt at all.
  - ``pending_review``: observed ids whose direct re-check hit a transient
    error.  They stay in ``observed_pending`` so a later run retries them,
    while the range scan itself is still marked complete.

Receipts are appended to ``receipts.jsonl``; stored project payloads
("落库") are appended to ``projects.jsonl``.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

import gitlab
import gitlab.exceptions

_DEFAULT_STATE: dict[str, Any] = {
    "round": 0,
    "upper_bound": None,
    "page_cursor": 0,
    "confirmed": [],
    "observed_pending": [],
    "absent": [],
    "pending_review": [],
    "scan_complete": False,
}


class ResumableProjectScanner:
    def __init__(
        self,
        gl: gitlab.Gitlab,
        state_dir: str | Path,
        page_size: int = 100,
        recheck_attempts: int = 2,
        log: Callable[[str], None] = print,
    ) -> None:
        self._gl = gl
        self._dir = Path(state_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self.page_size = page_size
        self.recheck_attempts = recheck_attempts
        self._log = log
        # Hook invoked after a project is confirmed and the state is durable.
        # The demo uses it to simulate a hard process crash mid-page.
        self.on_project_confirmed: Callable[[int], None] = lambda pid: None
        self._rechecked_this_run: set[int] = set()
        self.state = self._load_state()

    # ------------------------------------------------------------------
    # durable state
    # ------------------------------------------------------------------
    def _load_state(self) -> dict[str, Any]:
        path = self._dir / "state.json"
        if path.exists():
            return json.loads(path.read_text())
        return dict(_DEFAULT_STATE)

    def _save_state(self) -> None:
        tmp = self._dir / "state.json.tmp"
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        os.replace(tmp, self._dir / "state.json")

    def _receipt(self, record: dict[str, Any]) -> None:
        record = {"ts": round(time.time(), 3), "round": self.state["round"], **record}
        with (self._dir / "receipts.jsonl").open("a") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    def _store_project(self, project: dict[str, Any]) -> None:
        with (self._dir / "projects.jsonl").open("a") as fh:
            fh.write(json.dumps(project, sort_keys=True) + "\n")

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    def run_round(self) -> None:
        st = self.state
        self._rechecked_this_run = set()
        if st["upper_bound"] is None or (
            st["scan_complete"] and not st["observed_pending"]
        ):
            self._begin_round()
        if not st["scan_complete"]:
            self._scan_range()
            # scan reached the round's upper bound: anything still pending
            # was observed earlier but is no longer listed -> direct re-check
            self._resolve_vanished(list(st["observed_pending"]))
            st["scan_complete"] = True
            self._save_state()
        elif st["observed_pending"]:
            # previous run left unresolvable re-checks; retry them
            self._resolve_vanished(list(st["observed_pending"]))
        self._receipt(
            {
                "type": "round",
                "upper_bound": st["upper_bound"],
                "range_scan": "complete",
                "page_cursor": st["page_cursor"],
                "pending_review": sorted(st["pending_review"]),
            }
        )
        self._log(
            f"round {st['round']}: range scan complete "
            f"(cursor={st['page_cursor']}, pending_review={sorted(st['pending_review'])})"
        )

    # ------------------------------------------------------------------
    # round / scan
    # ------------------------------------------------------------------
    def _begin_round(self) -> None:
        st = self.state
        bound = self._fetch_upper_bound()
        st["round"] += 1
        st["upper_bound"] = bound
        st["scan_complete"] = False
        self._save_state()
        self._log(f"round {st['round']}: upper bound = {bound}")

    def _fetch_upper_bound(self) -> int:
        result = self._gl.http_get(
            "/projects",
            query_data={"order_by": "id", "sort": "desc", "per_page": 1},
        )
        return result[0]["id"] if result else 0

    def _scan_range(self) -> None:
        st = self.state
        next_url: str | None = None  # process-local only, never persisted
        while st["page_cursor"] < st["upper_bound"]:
            if next_url is None:
                # Keyset fallback: the only way to (re)enter the listing.
                # On restart we land here because no successor URL is ever
                # persisted; already confirmed ids are re-read and skipped.
                query: dict[str, Any] = {
                    "order_by": "id",
                    "sort": "asc",
                    "per_page": self.page_size,
                }
                if st["page_cursor"]:
                    query["id_after"] = st["page_cursor"]
                resp = self._gl.http_get("/projects", query_data=query, raw=True)
            else:
                resp = self._gl.http_get(next_url, raw=True)
            page = resp.json()
            raw_ids = [p["id"] for p in page]
            if not raw_ids:
                break
            in_range = [p for p in page if p["id"] <= st["upper_bound"]]

            known = set(st["confirmed"]) | set(st["observed_pending"])
            fresh = [p["id"] for p in in_range if p["id"] not in known]
            if fresh:
                st["observed_pending"] = sorted(st["observed_pending"] + fresh)
                self._save_state()

            # The listing is ascending and complete: a pending id smaller
            # than every id on this page can never appear again.
            vanished = [
                pid
                for pid in st["observed_pending"]
                if pid not in raw_ids and pid < max(raw_ids)
            ]
            self._resolve_vanished(vanished)

            for project in in_range:
                self._confirm_project(project)

            if in_range:
                st["page_cursor"] = max(st["page_cursor"], max(p["id"] for p in in_range))
                self._save_state()

            next_link = resp.links.get("next")
            next_url = next_link["url"] if next_link else None
            if next_url is None or max(raw_ids) > st["upper_bound"]:
                break

    def _confirm_project(self, project: dict[str, Any]) -> None:
        st = self.state
        pid = project["id"]
        if pid in st["confirmed"]:
            self._log(f"project {pid}: re-read, already confirmed -> skipped")
            return
        self._store_project(project)  # 落库
        st["observed_pending"] = [i for i in st["observed_pending"] if i != pid]
        st["confirmed"] = sorted(st["confirmed"] + [pid])
        st["pending_review"] = [i for i in st["pending_review"] if i != pid]
        self._save_state()
        self._receipt({"type": "project", "id": pid, "status": "confirmed"})
        self._log(f"project {pid}: confirmed")
        self.on_project_confirmed(pid)

    # ------------------------------------------------------------------
    # absence handling
    # ------------------------------------------------------------------
    def _resolve_vanished(self, ids: list[int]) -> None:
        st = self.state
        for pid in sorted(ids):
            if pid not in st["observed_pending"]:
                continue
            if pid in self._rechecked_this_run:
                continue  # one direct re-check per id per run
            self._rechecked_this_run.add(pid)
            outcome, project = self._check_project(pid)
            if outcome == "present":
                self._log(f"project {pid}: visible again via direct GET -> confirmed")
                self._confirm_project(project)
            elif outcome == "absent":
                st["observed_pending"] = [i for i in st["observed_pending"] if i != pid]
                st["pending_review"] = [i for i in st["pending_review"] if i != pid]
                st["absent"] = sorted(st["absent"] + [pid])
                self._save_state()
                self._receipt(
                    {
                        "type": "project",
                        "id": pid,
                        "status": "absent",
                        "basis": f"GET /projects/{pid} -> 404",
                    }
                )
                self._log(f"project {pid}: direct GET -> 404 -> absent receipt")
            else:
                if pid not in st["pending_review"]:
                    st["pending_review"] = sorted(st["pending_review"] + [pid])
                    self._save_state()
                    self._receipt(
                        {
                            "type": "project",
                            "id": pid,
                            "status": "pending_review",
                            "reason": "transient error on direct GET",
                        }
                    )
                self._log(f"project {pid}: re-check inconclusive -> pending review")

    def _check_project(self, pid: int) -> tuple[str, dict[str, Any] | None]:
        for attempt in range(1, self.recheck_attempts + 1):
            try:
                project = self._gl.http_get(f"/projects/{pid}")
                return "present", project
            except gitlab.exceptions.GitlabHttpError as exc:
                if exc.response_code == 404:
                    return "absent", None
                self._log(
                    f"project {pid}: GET attempt {attempt} -> HTTP "
                    f"{exc.response_code} (transient)"
                )
            except gitlab.exceptions.GitlabConnectionError:
                self._log(f"project {pid}: GET attempt {attempt} -> connection error")
        return "unknown", None
