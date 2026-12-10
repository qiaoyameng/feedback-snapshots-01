#!/usr/bin/env python3
"""Root-level facade for the stock-reference verification toolkit.

Invokable as ``python stock_ref.py report <bundle.json>`` and importable as
``import stock_ref`` with the same public API as the ``stockref`` package.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from stockref.cli import main  # noqa: E402
from stockref import (  # noqa: E402
    build_report,
    resolve_bundle,
    resolve_card,
    recheck_after,
    apply_change,
    load_bundle,
    load_event,
    extract_html,
    extract_source,
    build_state,
    affected_closure,
    summarize,
    REASON_CYCLE,
    REASON_DUPLICATE_OFFICIAL,
    REASON_REFERENCE_WITHDRAWN,
    REASON_REFERENCE_NOT_FOUND,
)

__all__ = [
    "main",
    "build_report",
    "resolve_bundle",
    "resolve_card",
    "recheck_after",
    "apply_change",
    "load_bundle",
    "load_event",
    "extract_html",
    "extract_source",
    "build_state",
    "affected_closure",
    "summarize",
    "REASON_CYCLE",
    "REASON_DUPLICATE_OFFICIAL",
    "REASON_REFERENCE_WITHDRAWN",
    "REASON_REFERENCE_NOT_FOUND",
]

if __name__ == "__main__":
    raise SystemExit(main())
