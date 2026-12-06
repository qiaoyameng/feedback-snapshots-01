"""In-process HTTP transport for the sample dispatcher.

The validation environment may forbid binding loopback TCP sockets (sandboxed
CI shells).  This transport wires the real ``python-gitlab`` client through
the ``responses`` library to :class:`~daily_report.sample_server.SampleDispatcher`,
so the exact same scenario routing, fault injection and force-push script is
exercised by the real request/response stack (URL building, query encoding,
JSON decoding and gitlab exception mapping) without opening a socket.

The TCP sample server in :mod:`daily_report.sample_server` is the primary
"本机 HTTP 样例"; this module is the socket-free twin used by the pytest
suite and by ``scripts/verify_daily_report.py --in-process``.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from responses import RequestsMock

from .gitlab_source import GitLabSource
from .sample_server import ROSTERS, SCENARIOS, SampleDispatcher, SampleState

MOCK_BASE_URL = "http://daily-report-sample.local"

_CATCH_ALL = re.compile(r"^https?://")


class SampleTransport:
    """Context manager: a ``responses`` mock backed by the sample dispatcher."""

    def __init__(self, scenario: str = "saga-transient", roster: str = "release") -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"unknown scenario {scenario!r}")
        if roster not in ROSTERS:
            raise ValueError(f"unknown roster {roster!r}")
        self.state = SampleState(scenario=scenario, roster=roster)
        self.dispatcher = SampleDispatcher(self.state)
        self._mock = RequestsMock(assert_all_requests_are_fired=False)

    @property
    def base_url(self) -> str:
        return MOCK_BASE_URL

    def __enter__(self) -> "SampleTransport":
        self._mock.start()
        for method in ("GET", "POST", "PUT", "DELETE", "HEAD"):
            self._mock.add_callback(
                method,
                _CATCH_ALL,
                callback=self._callback,
            )
        return self

    def __exit__(self, *exc: object) -> None:
        self._mock.stop()

    def _callback(self, request: Any) -> tuple[int, dict[str, str], bytes]:
        parsed = urlparse(request.url)
        query = parse_qs(parsed.query)
        body: dict[str, Any] | None = None
        if request.body:
            raw = request.body
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            if isinstance(raw, str) and raw:
                try:
                    parsed_body = json.loads(raw)
                    if isinstance(parsed_body, dict):
                        body = parsed_body
                except json.JSONDecodeError:
                    body = None
        result = self.dispatcher.dispatch(request.method, parsed.path, query, body)
        headers = dict(result.headers)
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
        return result.status, headers, result.to_body()

    def source(self, *, timeout: float = 10.0) -> GitLabSource:
        """Build a python-gitlab source whose requests are intercepted here."""
        return GitLabSource(self.base_url, token="sample-token", timeout=timeout)

    def control(self, action: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self.dispatcher.dispatch("POST", f"/__control/{action}", {}, body or {})
        return result.payload  # type: ignore[return-value]

    def requests(self) -> list[dict[str, Any]]:
        with self.state.lock:
            return list(self.state.request_log)
