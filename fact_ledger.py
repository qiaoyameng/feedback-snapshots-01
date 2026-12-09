"""Compatibility shim: import the rename-aware fact table as ``fact_ledger``.

The canonical implementation lives in the :mod:`fact_table` package; this
module re-exports its full public API so applications and tests can use
either name.
"""

from __future__ import annotations

from fact_table import *  # noqa: F403
