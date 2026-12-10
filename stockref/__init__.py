"""stockref: repository card ``data-stock-ref`` verification toolkit.

Public entry points:

* :func:`load_bundle` -- load a manifest/directory/inline bundle.
* :func:`build_report` / :func:`resolve_bundle` -- produce the per-card 出件.
* :func:`recheck_after` / :func:`apply_change` -- affected-only incremental recheck.
* :func:`extract_html` -- parse an HTML page/fragment string directly.
"""

from .bundle import (
    BUNDLE_SCHEMA,
    REPORT_SCHEMA,
    build_state,
    load_bundle,
    load_event,
    normalize_bundle,
    select_events,
)
from .extractor import extract_html, extract_source
from .incremental import affected_closure, apply_change, recheck_after
from .resolver import (
    REASON_CYCLE,
    REASON_DUPLICATE_OFFICIAL,
    REASON_REFERENCE_NOT_FOUND,
    REASON_REFERENCE_WITHDRAWN,
    build_report,
    resolve_bundle,
    resolve_card,
    summarize,
)

__version__ = "1.0.0"

__all__ = [
    "BUNDLE_SCHEMA",
    "REPORT_SCHEMA",
    "build_state",
    "load_bundle",
    "load_event",
    "normalize_bundle",
    "select_events",
    "extract_html",
    "extract_source",
    "affected_closure",
    "apply_change",
    "recheck_after",
    "REASON_CYCLE",
    "REASON_DUPLICATE_OFFICIAL",
    "REASON_REFERENCE_NOT_FOUND",
    "REASON_REFERENCE_WITHDRAWN",
    "build_report",
    "resolve_bundle",
    "resolve_card",
    "summarize",
    "__version__",
]
