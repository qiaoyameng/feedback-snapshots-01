"""Transport layer for catalog detail fetches.

The coordinator only depends on the small :class:`Transport` interface. Tests
and the deterministic scenario use :class:`ScriptedTransport`, which records
every actual call and can hold a response behind a threading gate so that
cancellation can happen strictly before the server response arrives.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .models import FetchResponse


class TransportError(RuntimeError):
    """Raised when an underlying fetch cannot be completed."""


@dataclass
class ScriptedCall:
    seq: int
    url: str
    entered_at: float
    started: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)
    returned_at: Optional[float] = None
    response: Any = None
    error: Optional[BaseException] = None

    def wait_started(self, timeout=None):
        return self.started.wait(timeout)

    def wait_returned(self, timeout=None):
        return self.released.wait(timeout)


@dataclass
class Script:
    body: bytes = b""
    status: int = 200
    source: Optional[str] = None
    material: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)
    gate: Optional[threading.Event] = None
    delay: float = 0.0
    error: Optional[BaseException] = None
    handler: Optional[Callable[[str], Any]] = None


class Transport:
    """Abstract fetch transport."""

    def fetch(self, url):  # pragma: no cover - interface
        raise NotImplementedError


class CallableTransport(Transport):
    """Adapt a plain ``callable(url) -> bytes | FetchResponse`` to Transport."""

    def __init__(self, fetcher):
        if not callable(fetcher):
            raise TypeError("fetcher must be callable")
        self._fetcher = fetcher
        self.calls: List[str] = []

    def fetch(self, url):
        self.calls.append(url)
        result = self._fetcher(url)
        if isinstance(result, FetchResponse):
            return result
        body = result if isinstance(result, (bytes, bytearray)) else str(result).encode("utf-8")
        return FetchResponse(url=url, body=bytes(body), source=url, material=url)


class ScriptedTransport(Transport):
    """Deterministic in-memory transport with per-url response scripts.

    Scripts for a url are consumed in call order. A script carrying a
    ``gate`` blocks the calling fetch until the gate is set, which lets the
    scenario cancel waiters while the shared request is still in flight.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._scripts: Dict[str, List[Script]] = {}
        self._handlers: Dict[str, Callable[[str], Any]] = {}
        self.calls: List[ScriptedCall] = []
        self._seq = 0

    def script(self, url, body=b"", *, status=200, source=None, material=None,
               headers=None, gate=None, delay=0.0, error=None, handler=None):
        with self._lock:
            self._scripts.setdefault(url, []).append(
                Script(body=body if isinstance(body, bytes) else str(body).encode("utf-8"),
                       status=status, source=source, material=material,
                       headers=dict(headers or {}), gate=gate, delay=delay,
                       error=error, handler=handler)
            )
        return self

    def set_handler(self, url, handler):
        with self._lock:
            self._handlers[url] = handler
        return self

    def wait_for_call(self, url, timeout=5.0):
        deadline = None if timeout is None else self._clock() + timeout
        with self._condition:
            while True:
                for call in reversed(self.calls):
                    if call.url == url:
                        return call
                remaining = None if deadline is None else deadline - self._clock()
                if remaining is not None and remaining <= 0:
                    return None
                self._condition.wait(remaining)

    def wait_for_calls(self, count, timeout=5.0):
        deadline = None if timeout is None else self._clock() + timeout
        with self._condition:
            while len(self.calls) < count:
                remaining = None if deadline is None else deadline - self._clock()
                if remaining is not None and remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True

    def call_urls(self):
        with self._lock:
            return [call.url for call in self.calls]

    def call_records(self):
        with self._lock:
            return [
                {"seq": call.seq, "url": call.url,
                 "entered_at": call.entered_at, "returned_at": call.returned_at}
                for call in self.calls
            ]

    def fetch(self, url):
        with self._lock:
            self._seq += 1
            call = ScriptedCall(seq=self._seq, url=url, entered_at=self._clock())
            self.calls.append(call)
            self._condition.notify_all()
            script_list = self._scripts.get(url)
            script = script_list.pop(0) if script_list else None
            handler = self._handlers.get(url)
        call.started.set()

        if script is not None and script.gate is not None:
            script.gate.wait()
        if script is not None and script.delay:
            time.sleep(script.delay)

        try:
            if script is not None and script.error is not None:
                raise script.error
            if script is not None and script.handler is not None:
                result = script.handler(url)
            elif handler is not None:
                result = handler(url)
            elif script is not None:
                from .models import FetchResponse

                result = FetchResponse(
                    url=url, body=script.body, status=script.status,
                    source=script.source or url,
                    material=script.material or script.source or url,
                    headers=script.headers,
                )
            else:
                from .models import FetchResponse

                result = FetchResponse(
                    url=url, body=("material for %s" % url).encode("utf-8"),
                    source=url, material=url,
                )
            call.response = result
            return result
        except BaseException as exc:  # noqa: BLE001 - recorded for the waiter
            call.error = exc
            raise
        finally:
            call.returned_at = self._clock()
            call.released.set()


class HttpTransport(Transport):
    """Minimal stdlib HTTP transport (used by real, non-scripted runs)."""

    def __init__(self, opener=None, timeout=10.0):
        self._opener = opener
        self.timeout = timeout

    def fetch(self, url):
        import urllib.request

        from .models import FetchResponse

        opener = self._opener or urllib.request.build_opener()
        request = urllib.request.Request(url, headers={"User-Agent": "catalog-dispatch/1.0"})
        with opener.open(request, timeout=self.timeout) as response:
            body = response.read()
            return FetchResponse(
                url=url, body=body, status=getattr(response, "status", 200),
                source=url, material=url,
                headers={key: value for key, value in response.headers.items()},
            )
