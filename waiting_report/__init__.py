"""Offline replayable compliance report for two factory waiting-time histograms.

The package reads Prometheus text exposition dumps (client-emitted ``/metrics``
bodies captured offline) and issues versioned threshold compliance tables that
only claim exact compliant counts when a certified bucket actually aligns with
the threshold. When only bracketing buckets exist it publishes a provable range
and names the constraining station and buckets.
"""

from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
WORKSPACE_ROOT = PACKAGE_DIR.parent

__version__ = "1.0.0"
