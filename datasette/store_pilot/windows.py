"""Independent draw-window sessions with isolated caches.

Three independent draw windows opened concurrently must never read each other's
caches. Each :class:`DrawWindow` owns a private :class:`WindowCache` and all
cache keys are additionally namespaced by ``window_id``/``version_id`` and a
design fingerprint. There is deliberately no module-level shared analysis
cache.
"""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any, Callable, Optional

from .engine import analyze_window


class WindowCache:
    """Small thread-safe, window-private key/value cache."""

    def __init__(self, namespace: str = "window") -> None:
        self.namespace = namespace
        self._store: dict[str, Any] = {}
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def _key(self, key: str) -> str:
        return f"{self.namespace}\x1f{key}"

    def get(self, key: str) -> Any:
        full_key = self._key(key)
        with self._lock:
            if full_key in self._store:
                self.hits += 1
                return self._store[full_key]
            self.misses += 1
            return None

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._store[self._key(key)] = value

    def get_or_set(self, key: str, factory: Callable[[], Any]) -> Any:
        value = self.get(key)
        if value is not None:
            return value
        value = factory()
        self.set(key, value)
        return value

    def keys(self) -> list[str]:
        prefix = f"{self.namespace}\x1f"
        with self._lock:
            return [key[len(prefix):] for key in self._store if key.startswith(prefix)]

    def raw_keys(self) -> list[str]:
        with self._lock:
            return list(self._store.keys())

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)


def design_fingerprint(result: dict[str, Any]) -> str:
    """Stable fingerprint of the design slice that drives enumeration."""
    payload = {
        "window": result["window"]["window_id"],
        "version": result["version"]["version_id"],
        "pairs": [
            (
                p["pair_id"],
                p["ticket_id"],
                p["included"],
                tuple(
                    (s["store_id"], s["original_arm"], s["pass_rate"], s["n_obs"])
                    for s in p["stores"]
                ),
                p["exclusion"]["code"] if p["exclusion"] else None,
            )
            for p in result["pairs"]
        ],
        "registry": [
            (
                t["ticket_id"],
                [
                    (
                        a["allocation_id"],
                        a["original_chance"],
                        json.dumps(a["assignment"], sort_keys=True, ensure_ascii=False),
                        a["is_observed"],
                    )
                    for a in t["allocations"]
                ],
            )
            for t in result["ticket_registry"]
        ],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


class DrawWindow:
    """An independent randomization-analysis window.

    Each instance binds one database/window/version scope and owns its cache.
    Instances are safe to use from separate threads; a single instance's cache
    is guarded by a lock.
    """

    def __init__(
        self,
        db_path: str,
        window_id: str,
        version_id: Optional[str] = None,
        *,
        cache: Optional[WindowCache] = None,
        label: Optional[str] = None,
    ) -> None:
        self.db_path = str(db_path)
        self.window_id = window_id
        self.version_id = version_id
        self.label = label or window_id
        self.cache = cache if cache is not None else WindowCache(
            namespace=f"draw-window:{window_id}:{version_id or 'latest'}"
        )
        self._lock = threading.Lock()

    def analyze(self, *, persist: bool = False, use_cache: bool = True) -> dict[str, Any]:
        cache_key = f"analysis:{self.version_id or 'latest'}:{self.window_id}"
        if use_cache and not persist:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached
        with self._lock:
            result = analyze_window(
                self.db_path,
                self.window_id,
                self.version_id,
                persist=persist,
            )
            if use_cache and not persist:
                self.cache.set(cache_key, result)
        return result

    def fingerprint(self) -> str:
        return design_fingerprint(self.analyze())


def analyze_window_with_cache(
    db_path: str,
    window_id: str,
    version_id: Optional[str] = None,
    *,
    cache: Optional[WindowCache] = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Functional entry point with an explicit per-window cache."""
    window = DrawWindow(
        db_path, window_id, version_id, cache=cache, label=window_id
    )
    return window.analyze(persist=persist)
