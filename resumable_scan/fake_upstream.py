"""File-backed fake GitLab upstream used by the demo.

The environment cannot bind sockets, so instead of a TCP server the fake
upstream is a ``requests`` transport adapter: python-gitlab builds real
prepared HTTP requests (method, full URL, headers) and the adapter answers
them with real ``requests.Response`` objects (status, ``Link`` header,
JSON body).  Upstream state lives in ``<dir>/upstream.json`` and every
request is appended to ``<dir>/requests.jsonl``, so the upstream is shared
across the demo's separate OS processes and survives their crashes.

Simulates:
* keyset-paginated ``GET /api/v4/projects`` (``order_by``, ``sort``,
  ``per_page``, ``id_after``) with ``Link: ...; rel="next"`` successor URLs;
* successor URLs that expire when the upstream "restarts": every issued
  next URL carries a ``cursor_token`` bound to the current boot nonce, and
  ``rotate_nonce()`` makes old URLs answer 410 Gone;
* single-project ``GET /api/v4/projects/<id>`` returning 200 or 404;
* deletion/creation of projects between runs and transient 500 failures
  on single-project lookups.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from requests.structures import CaseInsensitiveDict

BASE_URL = "http://gitlab.fake"


# ---------------------------------------------------------------------------
# state helpers
# ---------------------------------------------------------------------------
def _state_path(directory: str | Path) -> Path:
    return Path(directory) / "upstream.json"


def _load(directory: str | Path) -> dict:
    return json.loads(_state_path(directory).read_text())


def _save(directory: str | Path, state: dict) -> None:
    tmp = Path(directory) / "upstream.json.tmp"
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    os.replace(tmp, _state_path(directory))


def init_upstream(directory: str | Path, project_ids: list[int]) -> None:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    _save(
        directory,
        {
            "nonce": secrets.token_hex(4),
            "projects": {
                str(pid): {
                    "id": pid,
                    "name": f"project-{pid}",
                    "path_with_namespace": f"grp/project-{pid}",
                }
                for pid in project_ids
            },
            "transient_failures": {},
            "issued_next_links": [],
        },
    )


def delete_project(directory: str | Path, pid: int) -> None:
    state = _load(directory)
    state["projects"].pop(str(pid), None)
    _save(directory, state)


def add_project(directory: str | Path, pid: int) -> None:
    state = _load(directory)
    state["projects"][str(pid)] = {
        "id": pid,
        "name": f"project-{pid}",
        "path_with_namespace": f"grp/project-{pid}",
    }
    _save(directory, state)


def rotate_nonce(directory: str | Path) -> None:
    """Simulate an upstream restart: previously issued successor URLs
    become invalid (410 Gone)."""
    state = _load(directory)
    state["nonce"] = secrets.token_hex(4)
    _save(directory, state)


def fail_next_lookups(directory: str | Path, pid: int, times: int) -> None:
    state = _load(directory)
    state["transient_failures"][str(pid)] = times
    _save(directory, state)


def read_request_log(directory: str | Path) -> list[dict]:
    path = Path(directory) / "requests.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def issued_next_links(directory: str | Path) -> list[str]:
    return _load(directory)["issued_next_links"]


# ---------------------------------------------------------------------------
# request routing
# ---------------------------------------------------------------------------
def handle_request(
    directory: str | Path, method: str, url: str
) -> tuple[int, dict[str, str], object]:
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    state = _load(directory)
    status, headers, body = _route(state, parsed.path, params)
    _save(directory, state)
    with (Path(directory) / "requests.jsonl").open("a") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": round(time.time(), 3),
                    "method": method,
                    "path": parsed.path,
                    "query": parsed.query,
                    "status": status,
                },
                sort_keys=True,
            )
            + "\n"
        )
    return status, headers, body


def _route(
    state: dict, path: str, params: dict[str, list[str]]
) -> tuple[int, dict[str, str], object]:
    projects = state["projects"]

    if path == "/api/v4/projects":
        token = params.get("cursor_token", [None])[0]
        if token is not None and token != state["nonce"]:
            return 410, {}, {"message": "successor URL expired"}
        sort = params.get("sort", ["asc"])[0]
        per_page = int(params.get("per_page", ["20"])[0])
        id_after = int(params.get("id_after", ["0"])[0])
        ids = sorted(int(pid) for pid in projects if int(pid) > id_after)
        if sort == "desc":
            ids = sorted(ids, reverse=True)
        page, rest = ids[:per_page], ids[per_page:]
        headers: dict[str, str] = {}
        if rest:
            query = urlencode(
                {
                    "order_by": "id",
                    "sort": sort,
                    "per_page": per_page,
                    "id_after": min(page) if sort == "desc" else max(page),
                    "cursor_token": state["nonce"],
                }
            )
            next_url = f"{BASE_URL}/api/v4/projects?{query}"
            headers["Link"] = f'<{next_url}>; rel="next"'
            state["issued_next_links"].append(next_url)
        return 200, headers, [projects[str(pid)] for pid in page]

    prefix = "/api/v4/projects/"
    if path.startswith(prefix):
        pid = path[len(prefix):]
        if state["transient_failures"].get(pid, 0) > 0:
            state["transient_failures"][pid] -= 1
            return 500, {}, {"message": "Internal Server Error"}
        if pid in projects:
            return 200, {}, projects[pid]
        return 404, {}, {"message": "404 Project Not Found"}

    return 404, {}, {"message": "unknown endpoint"}


# ---------------------------------------------------------------------------
# requests transport adapter
# ---------------------------------------------------------------------------
class FakeGitLabAdapter(requests.adapters.BaseAdapter):
    """Answers HTTP requests from the file-backed fake upstream."""

    def __init__(self, upstream_dir: str | Path) -> None:
        super().__init__()
        self._dir = upstream_dir

    def send(self, request, **kwargs):  # noqa: ANN001, ANN201
        status, headers, body = handle_request(self._dir, request.method, request.url)
        response = requests.Response()
        response.status_code = status
        response.headers = CaseInsensitiveDict(
            {"Content-Type": "application/json", **headers}
        )
        response._content = json.dumps(body).encode()
        response.url = request.url
        response.request = request
        response.encoding = "utf-8"
        return response

    def close(self) -> None:
        pass


def make_session(upstream_dir: str | Path) -> requests.Session:
    session = requests.Session()
    session.mount("http://", FakeGitLabAdapter(upstream_dir))
    return session
