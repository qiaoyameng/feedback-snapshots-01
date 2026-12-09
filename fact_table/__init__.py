"""Rename-aware, deduplicating change-stream fact table for MongoDB ingestion.

The package turns dual change-stream listeners (a collection watch that can
be invalidated by a rename and a database watch that still receives the
``rename`` event) into one durable fact table with:

* source lineage / generation tracking across collection renames and recycled
  names (``initial`` / ``rename_continuation`` / ``name_reuse``);
* exactly-once confirmation of the same underlying event across listeners,
  while keeping identical-content records from different generations distinct;
* atomic fact + checkpoint commits so a process exit never loses the tail
  event, with separate empty-batch head evidence;
* checkpoint-based recovery that re-reads only the unconfirmed tail;
* threaded and async fan-in runners so a delayed listener cannot block the
  other gap-free paths.

The engine is transport agnostic; :mod:`fact_table.sources` provides a
scripted in-process source for tests and :mod:`fact_table.pymongo_adapter`
wires real PyMongo change streams.

Most users start with :class:`FactTable` and :func:`fact_table.scenario.run_narrative`.
"""

from __future__ import annotations

from .ledger import BatchResult, FactTable, IngestResult, Record
from .model import (
    BUSINESS_KINDS,
    CONTROL_KINDS,
    ChangeEvent,
    build_token,
    canonical_json,
    fact_key_for,
    origin_key_for,
    token_seq,
)
from .registry import Classification, SourceRegistry, Transition
from .runner import AsyncWatchRunner, WatchRunner, WatchSpec, WatchStat, drain_stream
from .sources import (
    AsyncScriptedChangeStream,
    DelayGate,
    ScriptedChangeLog,
    ScriptedChangeStream,
    make_change,
)
from .store import DurableStore

__version__ = "1.0.0"

# Primary domain aliases.  The task brief calls the component the "fact table"
# and the durable ledger the "account/book"; both names resolve to the engine.
FactLedger = FactTable
ChangeFactTable = FactTable
ChangeLedger = FactTable
EventLedger = FactTable
CdcFactTable = FactTable
Ledger = FactTable

__all__ = [
    "BUSINESS_KINDS",
    "CONTROL_KINDS",
    "AsyncScriptedChangeStream",
    "AsyncWatchRunner",
    "BatchResult",
    "CdcFactTable",
    "ChangeEvent",
    "ChangeFactTable",
    "ChangeLedger",
    "Classification",
    "DelayGate",
    "DurableStore",
    "EventLedger",
    "Fact",
    "FactLedger",
    "FactTable",
    "IngestResult",
    "Ledger",
    "Record",
    "ScriptedChangeLog",
    "ScriptedChangeStream",
    "SourceRegistry",
    "Transition",
    "WatchRunner",
    "WatchSpec",
    "WatchStat",
    "__version__",
    "build_token",
    "canonical_json",
    "drain_stream",
    "fact_key_for",
    "make_change",
    "origin_key_for",
    "token_seq",
]


def __getattr__(name: str):
    if name == "Fact":
        from .ledger import Record as Fact  # query records are mapping/attribute records

        return Fact
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
