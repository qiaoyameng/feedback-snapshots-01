"""Process memory measurement helpers."""

from __future__ import annotations

import resource
import sys
import tracemalloc


def peak_rss_mib() -> float:
    """Peak resident set size of the current process in MiB.

    On macOS ``ru_maxrss`` is reported in bytes; on Linux it is KiB.
    """
    max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return max_rss / (1024 * 1024)
    return max_rss / 1024.0


def traced_peak_mib() -> float:
    if not tracemalloc.is_tracing():
        return 0.0
    _current, peak = tracemalloc.get_traced_memory()
    return peak / (1024 * 1024)
