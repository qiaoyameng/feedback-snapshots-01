"""Local HTTP sample of the GitLab v4 API used to validate the daily report.

It serves a small deterministic commit graph with two same-named refs
(branch ``release`` and tag ``release``) that share commits, plus optional
``gone`` / ``mystery`` branches for the deletion-vs-unobserved check.

The request routing/scenario logic lives in :class:`SampleDispatcher`, which is
transport-agnostic: the real :class:`SampleGitLabServer` HTTP server and the
``responses``-backed in-process transport in
:mod:`daily_report.mock_transport` both drive the exact same code.

Scripted scenarios (selected with ``--scenario`` or armed via the control
API):

* ``saga-transient`` -- branch ``release`` is force-pushed after its pinned
  old-chain page 1 is served; old-chain page 2 fails twice with 503 and then
  succeeds.  The same-named tag keeps pointing at its original head and the
  two refs collect a shared commit.
* ``saga-persistent`` -- same force-push, but the old-chain continuation
  page 2 always fails with 500, so the scan is partial and the fresh head
  re-check exposes the new head.
* ``saga-crash`` -- healthy pages plus the same force-push hook; used with
  the client crash hook to prove restart convergence.
* ``baseline`` -- healthy full roster, no faults.

Control endpoints (test harness only): ``/__control/state``,
``/__control/roster``, ``/__control/fault``, ``/__control/arm`` and
``/__control/reset``.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

PROJECT_ID = "42"
PROJECT_PATH = "demo/release-daily"

# 40-hex-char deterministic SHAs (each repeated pair is valid hex).
OLD_HEAD = "aa" * 20
OLD_MID = "ab" * 20
SHARED = "cc" * 20
BASE = "bb" * 20
TAG_HEAD = "d0" * 20
TAG_MID = "d1" * 20
NEW_HEAD = "e0" * 20
NEW_MID = "e1" * 20
GONE_HEAD = "f0" * 20
GONE_MID = "f2" * 20
MYSTERY_HEAD = "f1" * 20
MYSTERY_MID = "f3" * 20

SCENARIOS = ("baseline", "saga-transient", "saga-persistent", "saga-crash")
ROSTERS = ("full", "release", "gap")

# Ordered chains as newest -> oldest.
_CHAIN_ORDER: dict[str, list[str]] = {
    OLD_HEAD: [OLD_HEAD, OLD_MID, SHARED, BASE],
    TAG_HEAD: [TAG_HEAD, TAG_MID, SHARED, BASE],
    NEW_HEAD: [NEW_HEAD, NEW_MID, BASE],
    GONE_HEAD: [GONE_HEAD, GONE_MID, BASE],
    MYSTERY_HEAD: [MYSTERY_HEAD, MYSTERY_MID, BASE],
}

_PARENTS: dict[str, list[str]] = {
    OLD_HEAD: [OLD_MID],
    OLD_MID: [SHARED],
    SHARED: [BASE],
    BASE: [],
    TAG_HEAD: [TAG_MID],
    TAG_MID: [SHARED],
    NEW_HEAD: [NEW_MID],
    NEW_MID: [BASE],
    GONE_HEAD: [GONE_MID],
    GONE_MID: [BASE],
    MYSTERY_HEAD: [MYSTERY_MID],
    MYSTERY_MID: [BASE],
}

_DATES = {
    OLD_HEAD: "2026-12-01T08:00:00.000Z",
    OLD_MID: "2026-12-01T07:00:00.000Z",
    SHARED: "2026-11-30T12:00:00.000Z",
    BASE: "2026-11-29T12:00:00.000Z",
    TAG_HEAD: "2026-12-02T09:00:00.000Z",
    TAG_MID: "2026-12-02T08:00:00.000Z",
    NEW_HEAD: "2026-12-07T06:00:00.000Z",
    NEW_MID: "2026-12-07T05:00:00.000Z",
    GONE_HEAD: "2026-11-20T09:00:00.000Z",
    GONE_MID: "2026-11-20T08:00:00.000Z",
    MYSTERY_HEAD: "2026-11-21T09:00:00.000Z",
    MYSTERY_MID: "2026-11-21T08:00:00.000Z",
}

_TITLES = {
    OLD_HEAD: "old chain head: release tip before force push",
    OLD_MID: "old chain middle commit",
    SHARED: "shared commit collected by branch release and tag release",
    BASE: "common base commit",
    TAG_HEAD: "tag release head (unchanged)",
    TAG_MID: "tag release middle commit",
    NEW_HEAD: "new chain head after force push",
    NEW_MID: "new chain middle commit after force push",
    GONE_HEAD: "branch gone head (to be confirmed deleted via 404)",
    GONE_MID: "branch gone middle",
    MYSTERY_HEAD: "branch mystery head (verification fails 500)",
    MYSTERY_MID: "branch mystery middle",
}


def build_commit(sha: str, port: int = 0) -> dict[str, Any]:
    return {
        "id": sha,
        "short_id": sha[:8],
        "title": _TITLES.get(sha, f"commit {sha[:8]}"),
        "message": _TITLES.get(sha, f"commit {sha[:8]}\n"),
        "author_name": "Sample Author",
        "author_email": "sample@example.test",
        "authored_date": _DATES.get(sha, "2026-12-01T00:00:00.000Z"),
        "committed_date": _DATES.get(sha, "2026-12-01T00:00:00.000Z"),
        "parent_ids": list(_PARENTS.get(sha, [])),
        "web_url": f"http://127.0.0.1:{port}/{PROJECT_PATH}/-/commit/{sha}",
    }


class SampleState:
    """Mutable script state; every access is guarded by ``lock``."""

    def __init__(self, scenario: str = "saga-transient", roster: str = "release") -> None:
        self.lock = threading.RLock()
        self.scenario = scenario if scenario in SCENARIOS else "saga-transient"
        self.roster = roster if roster in ROSTERS else "release"
        self.port = 0
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.branch_heads: dict[str, str] = {
                "release": OLD_HEAD,
                "gone": GONE_HEAD,
                "mystery": MYSTERY_HEAD,
            }
            self.tag_heads: dict[str, str] = {"release": TAG_HEAD}
            self.force_pushed = False
            self.force_push_events: list[dict[str, Any]] = []
            self.fault_attempts: dict[str, int] = {}
            self.request_log: list[dict[str, Any]] = []
            self.started_at = time.time()
            self.fault_rules: dict[str, dict[str, Any]] = {}
            self.scripted_force_push = False
            self.arm_scenario(self.scenario)

    def arm_scenario(self, scenario: str) -> None:
        with self.lock:
            self.scenario = scenario
            self.fault_rules.clear()
            self.scripted_force_push = False
            if scenario == "saga-transient":
                self.fault_rules[f"{OLD_HEAD}|2"] = {
                    "mode": "fail_times",
                    "times": 2,
                    "status": 503,
                    "note": "old chain page 2 transient failure",
                }
                self.scripted_force_push = True
            elif scenario == "saga-persistent":
                self.fault_rules[f"{OLD_HEAD}|2"] = {
                    "mode": "always",
                    "status": 500,
                    "note": "old chain continuation page permanently unavailable",
                }
                self.scripted_force_push = True
            elif scenario == "saga-crash":
                self.scripted_force_push = True

    def log_request(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        status: int,
        note: str = "",
    ) -> None:
        with self.lock:
            self.request_log.append(
                {
                    "ts": time.time(),
                    "method": method,
                    "path": path,
                    "query": {k: (v[0] if len(v) == 1 else v) for k, v in query.items()},
                    "status": status,
                    "note": note,
                }
            )
            if len(self.request_log) > 1000:
                self.request_log[:] = self.request_log[-1000:]

    def chain_for(self, ref_name: str) -> list[str] | None:
        """Resolve ``ref_name`` (SHA or ref name) to newest-first SHAs."""
        with self.lock:
            if ref_name in _CHAIN_ORDER:
                return list(_CHAIN_ORDER[ref_name])
            if ref_name in self.branch_heads:
                return list(_CHAIN_ORDER[self.branch_heads[ref_name]])
            if ref_name in self.tag_heads:
                return list(_CHAIN_ORDER[self.tag_heads[ref_name]])
        return None

    def evaluate_commit_fault(self, ref_name: str, page: int) -> int | None:
        """Return an HTTP error status if the scripted fault fires."""
        key = f"{ref_name}|{page}"
        with self.lock:
            rule = self.fault_rules.get(key)
            if rule is None:
                return None
            count = self.fault_attempts.get(key, 0) + 1
            self.fault_attempts[key] = count
            if rule["mode"] == "always":
                return int(rule["status"])
            if rule["mode"] == "fail_times" and count <= int(rule["times"]):
                return int(rule["status"])
        return None

    def maybe_force_push_after_page_one(self, ref_name: str, page: int) -> None:
        with self.lock:
            if (
                self.scripted_force_push
                and not self.force_pushed
                and ref_name == OLD_HEAD
                and page == 1
            ):
                self.branch_heads["release"] = NEW_HEAD
                self.force_pushed = True
                self.force_push_events.append(
                    {
                        "after": f"commit page {OLD_HEAD}|1",
                        "new_head": NEW_HEAD,
                        "at": time.time(),
                    }
                )

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "scenario": self.scenario,
                "roster": self.roster,
                "port": self.port,
                "branch_heads": dict(self.branch_heads),
                "tag_heads": dict(self.tag_heads),
                "force_pushed": self.force_pushed,
                "force_push_events": list(self.force_push_events),
                "fault_attempts": dict(self.fault_attempts),
                "fault_rules": json.loads(json.dumps(self.fault_rules)),
                "request_count": len(self.request_log),
            }


@dataclass
class DispatchResult:
    status: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    def to_body(self) -> bytes:
        return json.dumps(self.payload, ensure_ascii=False).encode("utf-8")


class SampleDispatcher:
    """Transport-independent routing for the sample GitLab API + controls."""

    def __init__(self, state: SampleState) -> None:
        self.state = state

    def dispatch(
        self,
        method: str,
        raw_path: str,
        query: dict[str, list[str]] | None = None,
        body: dict[str, Any] | None = None,
    ) -> DispatchResult:
        query = query or {}
        path = unquote(urlparse(raw_path).path) if "://" in raw_path else unquote(raw_path)
        if method == "GET":
            return self._get(path, query)
        if method == "POST":
            return self._post(path, body or {})
        return DispatchResult(405, {"message": f"method {method} not allowed"})

    # ------------------------------------------------------------- control
    def _get(self, path: str, query: dict[str, list[str]]) -> DispatchResult:
        if path in ("/health", "/__control/health"):
            return DispatchResult(200, {"ok": True, "scenario": self.state.scenario})
        if path == "/__control/state":
            return DispatchResult(200, self.state.snapshot())
        if path == "/__control/requests":
            with self.state.lock:
                return DispatchResult(200, {"requests": list(self.state.request_log)})
        if path == "/api/v4/version":
            return DispatchResult(200, {"version": "17.0.0-sample", "revision": "sample"})
        if path.startswith("/api/v4/"):
            return self._api_get(path[len("/api/v4"):], query)
        return DispatchResult(404, {"message": f"Unknown path: {path}"})

    def _post(self, path: str, body: dict[str, Any]) -> DispatchResult:
        if path == "/__control/roster":
            roster = body.get("roster")
            if roster not in ROSTERS:
                return DispatchResult(400, {"message": f"roster must be one of {ROSTERS}"})
            with self.state.lock:
                self.state.roster = roster
            self.state.log_request("POST", path, {}, 200, f"roster={roster}")
            return DispatchResult(200, self.state.snapshot())
        if path == "/__control/fault":
            key = str(body.get("key", ""))
            if not key:
                return DispatchResult(400, {"message": "fault key required"})
            with self.state.lock:
                if body.get("clear"):
                    self.state.fault_rules.pop(key, None)
                else:
                    self.state.fault_rules[key] = {
                        "mode": body.get("mode", "always"),
                        "times": int(body.get("times", 1)),
                        "status": int(body.get("status", 500)),
                        "note": body.get("note", "control fault"),
                    }
            self.state.log_request("POST", path, {}, 200, f"fault {key}")
            return DispatchResult(200, self.state.snapshot())
        if path == "/__control/arm":
            scenario = str(body.get("scenario", "saga-transient"))
            self.state.arm_scenario(scenario)
            self.state.log_request("POST", path, {}, 200, f"arm={scenario}")
            return DispatchResult(200, self.state.snapshot())
        if path == "/__control/reset":
            roster = body.get("roster")
            scenario = body.get("scenario")
            if roster in ROSTERS:
                self.state.roster = roster
            if scenario in SCENARIOS:
                self.state.scenario = scenario
            self.state.reset()
            if roster in ROSTERS:
                self.state.roster = roster
            self.state.log_request("POST", path, {}, 200, "reset")
            return DispatchResult(200, self.state.snapshot())
        return DispatchResult(404, {"message": f"Unknown control path: {path}"})

    # ------------------------------------------------------------- GitLab API
    def _api_get(self, path: str, query: dict[str, list[str]]) -> DispatchResult:
        if path == f"/projects/{PROJECT_ID}" or path == f"/projects/{PROJECT_PATH}":
            self.state.log_request("GET", path, query, 200)
            return DispatchResult(
                200,
                {
                    "id": int(PROJECT_ID),
                    "description": "Local sample project for daily report validation",
                    "path": PROJECT_PATH,
                    "path_with_namespace": PROJECT_PATH,
                    "default_branch": "release",
                    "web_url": f"http://127.0.0.1:{self.state.port}/{PROJECT_PATH}",
                },
            )

        branches_list = f"/projects/{PROJECT_ID}/repository/branches"
        tags_list = f"/projects/{PROJECT_ID}/repository/tags"
        commits_path = f"/projects/{PROJECT_ID}/repository/commits"

        if path == branches_list:
            return self._branches_list(query)
        if path == tags_list:
            return self._tags_list(query)
        if path == commits_path:
            return self._commits(query)

        if path.startswith(f"{branches_list}/"):
            return self._branch_get(path[len(branches_list) + 1:], query)
        if path.startswith(f"{tags_list}/"):
            return self._tag_get(path[len(tags_list) + 1:], query)

        self.state.log_request("GET", path, query, 404)
        return DispatchResult(404, {"message": f"404 unknown sample route: {path}"})

    def _branch_object(self, name: str, sha: str) -> dict[str, Any]:
        return {
            "name": name,
            "commit": build_commit(sha, self.state.port),
            "protected": False,
            "default": name == "release",
            "developers_can_push": True,
            "developers_can_merge": True,
            "can_push": True,
            "web_url": f"http://127.0.0.1:{self.state.port}/{PROJECT_PATH}/-/tree/{name}",
        }

    def _tag_object(self, name: str, sha: str) -> dict[str, Any]:
        return {
            "name": name,
            "message": None,
            "target": sha,
            "commit": build_commit(sha, self.state.port),
            "protected": False,
            "created_at": "2026-12-02T09:00:00.000Z",
        }

    def _branches_list(self, query: dict[str, list[str]]) -> DispatchResult:
        with self.state.lock:
            roster = self.state.roster
            names = ["gone", "mystery", "release"] if roster == "full" else ["release"]
            payload = [
                self._branch_object(name, self.state.branch_heads[name]) for name in names
            ]
        self.state.log_request(
            "GET", "/projects/42/repository/branches", query, 200,
            f"roster={roster} n={len(payload)}",
        )
        return DispatchResult(200, payload)

    def _tags_list(self, query: dict[str, list[str]]) -> DispatchResult:
        with self.state.lock:
            payload = [
                self._tag_object(name, sha)
                for name, sha in sorted(self.state.tag_heads.items())
            ]
        self.state.log_request(
            "GET", "/projects/42/repository/tags", query, 200, f"n={len(payload)}"
        )
        return DispatchResult(200, payload)

    def _branch_get(self, name: str, query: dict[str, list[str]]) -> DispatchResult:
        with self.state.lock:
            roster = self.state.roster
            head = self.state.branch_heads.get(name)
        if name == "gone" and roster == "gap":
            self.state.log_request(
                "GET", f"/projects/42/repository/branches/{name}", query, 404,
                "confirmed deletion sample",
            )
            return DispatchResult(404, {"message": f"404 Branch Not Found: {name}"})
        if name == "mystery" and roster == "gap":
            self.state.log_request(
                "GET", f"/projects/42/repository/branches/{name}", query, 500,
                "verification failure sample",
            )
            return DispatchResult(500, {"message": "500 Internal Server Error (sample)"})
        if head is None:
            self.state.log_request(
                "GET", f"/projects/42/repository/branches/{name}", query, 404
            )
            return DispatchResult(404, {"message": f"404 Branch Not Found: {name}"})
        self.state.log_request(
            "GET", f"/projects/42/repository/branches/{name}", query, 200,
            f"head={head[:12]}",
        )
        return DispatchResult(200, self._branch_object(name, head))

    def _tag_get(self, name: str, query: dict[str, list[str]]) -> DispatchResult:
        with self.state.lock:
            sha = self.state.tag_heads.get(name)
        if sha is None:
            self.state.log_request(
                "GET", f"/projects/42/repository/tags/{name}", query, 404
            )
            return DispatchResult(404, {"message": f"404 Tag Not Found: {name}"})
        self.state.log_request(
            "GET", f"/projects/42/repository/tags/{name}", query, 200,
            f"head={sha[:12]}",
        )
        return DispatchResult(200, self._tag_object(name, sha))

    def _commits(self, query: dict[str, list[str]]) -> DispatchResult:
        ref_name = query.get("ref_name", [""])[0]
        try:
            page = int(query.get("page", ["1"])[0])
            per_page = int(query.get("per_page", ["20"])[0])
        except ValueError:
            page, per_page = 1, 20
        path = "/projects/42/repository/commits"

        fault_status = self.state.evaluate_commit_fault(ref_name, page)
        if fault_status is not None:
            self.state.log_request(
                "GET", path, query, fault_status,
                f"scripted fault {ref_name[:12]} p{page}",
            )
            message = {
                404: "404 Commit page not found (sample fault)",
                500: "500 Internal Server Error (sample continuation loss)",
                503: "503 Service Unavailable (sample transient failure)",
            }.get(fault_status, f"{fault_status} sample fault")
            return DispatchResult(fault_status, {"message": message})

        chain = self.state.chain_for(ref_name)
        if chain is None:
            self.state.log_request("GET", path, query, 404, f"unknown ref {ref_name}")
            return DispatchResult(404, {"message": f"404 ref or commit not found: {ref_name}"})

        total = len(chain)
        start = (page - 1) * per_page
        page_shas = chain[start:start + per_page]
        payload = [build_commit(sha, self.state.port) for sha in page_shas]
        total_pages = max(1, (total + per_page - 1) // per_page)
        headers = {
            "X-Page": str(page),
            "X-Per-Page": str(per_page),
            "X-Total": str(total),
            "X-Total-Pages": str(total_pages),
            "X-Next-Page": str(page + 1) if page < total_pages else "",
            "X-Prev-Page": str(page - 1) if page > 1 else "",
        }
        self.state.log_request(
            "GET", path, query, 200,
            f"ref={ref_name[:12]} p{page} items={len(payload)} chain={total}",
        )
        # The force-push is observed only after the old chain's first page is
        # delivered to the client.
        self.state.maybe_force_push_after_page_one(ref_name, page)
        return DispatchResult(200, payload, headers=headers)


def make_handler(dispatcher: SampleDispatcher) -> type[BaseHTTPRequestHandler]:
    class SampleHandler(BaseHTTPRequestHandler):
        server_version = "DailyReportSample/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            return

        def _send_result(self, result: DispatchResult) -> None:
            body = result.to_body()
            self.send_response(result.status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in result.headers.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if not length:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}

        def _parsed(self) -> tuple[str, dict[str, list[str]]]:
            parsed = urlparse(self.path)
            return parsed.path, parse_qs(parsed.query)

        def do_GET(self) -> None:  # noqa: N802
            path, query = self._parsed()
            self._send_result(dispatcher.dispatch("GET", path, query))

        def do_POST(self) -> None:  # noqa: N802
            path, query = self._parsed()
            body = self._read_json_body()
            self._send_result(dispatcher.dispatch("POST", path, query, body))

    return SampleHandler


class SampleGitLabServer:
    """Threaded real-HTTP sample with a lifecycle helper for harnesses."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        scenario: str = "saga-transient",
        roster: str = "release",
    ) -> None:
        self.state = SampleState(scenario=scenario, roster=roster)
        self.dispatcher = SampleDispatcher(self.state)
        handler = make_handler(self.dispatcher)
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        self.host, self.port = self.httpd.server_address[:2]
        self.state.port = self.port
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "SampleGitLabServer":
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, name="daily-report-sample", daemon=True
        )
        self._thread.start()
        self._wait_healthy()
        return self

    def _wait_healthy(self, timeout: float = 5.0) -> None:
        import urllib.request

        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/health", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except OSError:
                time.sleep(0.02)
        raise RuntimeError("sample server did not become healthy")

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            if self._thread is not None:
                self._thread.join(timeout=2)

    def control(self, action: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        import urllib.request

        data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/__control/{action}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def requests(self) -> list[dict[str, Any]]:
        import urllib.request

        with urllib.request.urlopen(f"{self.base_url}/__control/requests", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))["requests"]

    def __enter__(self) -> "SampleGitLabServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def can_bind_loopback() -> bool:
    """Probe whether this environment permits binding a loopback TCP socket."""
    import socket

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", 0))
            return True
        finally:
            probe.close()
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Local GitLab HTTP sample for daily_report"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--scenario", choices=SCENARIOS, default="saga-transient")
    parser.add_argument("--roster", choices=ROSTERS, default="release")
    args = parser.parse_args(argv)

    server = SampleGitLabServer(
        host=args.host, port=args.port, scenario=args.scenario, roster=args.roster
    )
    server.start()
    print(
        f"READY {json.dumps({'port': server.port, 'base_url': server.base_url,
                              'scenario': args.scenario, 'roster': args.roster})}",
        flush=True,
    )
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
