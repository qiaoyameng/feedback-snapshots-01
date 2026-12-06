"""Reviewable JMESPath -> JSONPath migration toolkit for Parsel configs.

The package replays old (JMESPath) and new (JSONPath) extraction queries against
captured original records, compares values, types, order and parent-record
attribution, runs the two JSONPath backends that Parsel integrates, and applies
an atomic per-config migration gate.

Entry points:

* ``python -m catalog_migration.replay replay`` — run the full replay.
* :mod:`catalog_migration.replay` — programmatic ``run_replay``.
* :mod:`catalog_migration.compare` — parent-aware comparison core.
"""

from __future__ import annotations

__version__ = "1.0.0"
