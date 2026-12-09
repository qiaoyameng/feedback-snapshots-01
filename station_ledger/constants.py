"""Shared vocabulary for the station-history ledger."""

from __future__ import annotations

# Resolution states recorded on canonical ledger rows.
BOUND = "bound"
NO_EVIDENCE = "no_evidence"
AMBIGUOUS = "ambiguous"

UNRESOLVED_STATES = frozenset({NO_EVIDENCE, AMBIGUOUS})

# Origin of a fact: written by the retired (name only) write side, or the
# current write side which knows the historical station directly.
ORIGIN_LEGACY = "legacy"
ORIGIN_NEW = "new"

# How a binding was produced.
RESOLVED_BY_BACKFILL = "backfill"
RESOLVED_BY_SOURCE = "source"
RESOLVED_BY_REPLAY = "replay"

# Correction kinds.
CORRECTION_HANDOVER = "handover"
CORRECTION_INTERVAL = "interval"

# Backfill run states.
RUN_RUNNING = "running"
RUN_COMPLETE = "complete"
RUN_INTERRUPTED = "interrupted"
