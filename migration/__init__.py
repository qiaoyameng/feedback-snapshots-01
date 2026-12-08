"""
Compatibility alias for the canonical ``cloudevents.migration`` package.

The migration ledger lives in ``src/cloudevents/migration`` (installed with
the SDK).  Some standalone scenario harnesses import it as a top-level
``migration`` package from the repository root; this module aliases the
canonical package and all of its submodules so both import styles resolve to
the same implementation and classes.
"""

from __future__ import annotations

import sys

import cloudevents.migration as _canonical

_SUBMODULES = (
    "errors",
    "time_evidence",
    "signing",
    "wire",
    "store",
    "legacy",
    "gateway",
    "review",
    "replay",
    "scenario",
    "drill",
    "service",
)

for _name in _SUBMODULES:
    _module = __import__(f"cloudevents.migration.{_name}", fromlist=[_name])
    sys.modules[f"migration.{_name}"] = _module

sys.modules[__name__] = _canonical
