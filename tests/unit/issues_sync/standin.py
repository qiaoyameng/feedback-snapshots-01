"""Local stand-in for the two-project, three-page recovery scenario."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import responses

PROJECT_IDS = {"a": "1", "b": "2"}
BASE = "http://localhost/api/v4"


class IssueStandIn:
    """Minimal GitLab issues API used to replay the incident deterministically.

    Project A pages (per_page=2):

    * page 1: #1 (opened, 1), #7 (opened, 10)
    * page 2: #7 (closed, 20), #8 (closed, 21)
    * page 3: #9 (opened, 30)

    Project B page 1: #7 (closed, 40).
    """

    def __init__(self) -> None:
        self.pages: dict[str, dict[int, list[dict[str, Any]]]] = {
            "1": {
                1: [
                    self._issue("A", 1, "opened", 1),
                    self._issue("A", 7, "opened", 10),
                ],
                2: [
                    self._issue("A", 7, "closed", 20),
                    self._issue("A", 8, "closed", 21),
                ],
                3: [self._issue("A", 9, "opened", 30)],
            },
            "2": {1: [self._issue("B", 7, "closed", 40)]},
        }
        self.requested_pages: list[tuple[str, int]] = []
        self.get_requests: list[tuple[str, int]] = []
        self.single_overrides: dict[tuple[str, int], dict[str, Any]] = {}
        self.insert_replay_row = False
        self.next_url_includes_page = True

    @staticmethod
    def _issue(project: str, iid: int, state: str, updated: int) -> dict[str, Any]:
        return {
            "id": {"A": 1000, "B": 2000}[project] + iid,
            "iid": iid,
            "project_id": int({"A": 1, "B": 2}[project]),
            "state": state,
            "updated_at": str(updated),
        }

    def _page(self, project: str, page: int) -> list[dict[str, Any]]:
        payload = list(self.pages[project].get(page, []))
        if project == "1" and page == 2 and self.insert_replay_row:
            payload.insert(1, self._issue("A", 7, "reopened", 20))
        return payload

    def links(self, project: str, page: int) -> dict[str, int | None]:
        total = len(self.pages[project])
        return {
            "page": page,
            "next": page + 1 if page < total else None,
            "prev": page - 1 if page > 1 else None,
            "total": total,
        }

    def install(self, rsps: responses.RequestsMock) -> None:
        rsps.add_callback(
            responses.GET,
            re.compile(rf"^{BASE}/projects/1/issues(?:\?.*)?$"),
            callback=self._list_callback,
        )
        rsps.add_callback(
            responses.GET,
            re.compile(rf"^{BASE}/projects/2/issues(?:\?.*)?$"),
            callback=self._list_callback,
        )
        rsps.add_callback(
            responses.GET,
            re.compile(rf"^{BASE}/projects/1/issues/\d+(?:\?.*)?$"),
            callback=self._get_callback,
        )
        rsps.add_callback(
            responses.GET,
            re.compile(rf"^{BASE}/projects/2/issues/\d+(?:\?.*)?$"),
            callback=self._get_callback,
        )

    def _list_callback(self, request: Any) -> tuple[int, dict[str, str], str]:
        parsed = urlparse(request.url)
        project = re.search(r"/projects/(\d+)/issues", parsed.path).group(1)
        query = parse_qs(parsed.query)
        page = int(query.get("page", ["1"])[0])
        per_page = int(query.get("per_page", ["2"])[0])
        self.requested_pages.append((project, page))

        payload = self._page(project, page)[:per_page]
        meta = self.links(project, page)
        headers = {
            "Content-Type": "application/json",
            "X-Page": str(meta["page"]),
            "X-Per-Page": str(per_page),
            "X-Total": "3" if project == "1" else "1",
            "X-Total-Pages": str(meta["total"]),
        }
        if meta["next"] is not None:
            headers["X-Next-Page"] = str(meta["next"])
            headers["Link"] = (
                f"<{BASE}/projects/{project}/issues?per_page={per_page}"
                f'&page={meta["next"]}&updated_after=0>; rel="next"'
            )
        else:
            headers["X-Next-Page"] = ""
        if meta["prev"] is not None:
            headers["X-Prev-Page"] = str(meta["prev"])

        return 200, headers, json.dumps(payload)

    def _get_callback(self, request: Any) -> tuple[int, dict[str, str], str]:
        parsed = urlparse(request.url)
        match = re.search(r"/projects/(\d+)/issues/(\d+)", parsed.path)
        project, iid = match.group(1), int(match.group(2))
        self.get_requests.append((project, iid))

        issue = self.single_overrides.get((project, iid))
        if issue is None:
            # A real single-issue lookup returns the current state. Resolve
            # the latest observed update; on a tie prefer the earliest
            # occurrence on the page.
            candidates = [
                row
                for page in sorted(self.pages[project])
                for row in self._page(project, page)
                if row["iid"] == iid
            ]
            issue = None
            if candidates:
                issue = max(
                    enumerate(candidates),
                    key=lambda pair: (float(pair[1]["updated_at"]), -pair[0]),
                )[1]
        if issue is None:
            return 404, {"Content-Type": "application/json"}, '{"message":"404"}'
        return 200, {"Content-Type": "application/json"}, json.dumps(issue)
