"""Versioned material-vocabulary engine.

The package provides immutable vocabulary snapshots, per-batch pinned versions,
alias-chain resolution with cycle/deprecated detection, per-row error records,
version-aware callbacks and context validators, an independent native loader
for differential parity checks and observable processing metrics.
"""

from __future__ import annotations

from .batch import BatchSession, LoadReport, RowResult
from .benchmark import BenchmarkResult, build_corpus, run_benchmark
from .context import (
    CallbackContext,
    CallbackDispatcher,
    RowContext,
    category_context_rule,
    required_fields_rule,
)
from .errors import VocabBatchClosed, VocabError, VocabVersionNotFound
from .model import (
    AliasEdge,
    ContextViolation,
    Errata,
    ProcessingStats,
    ResolveCode,
    ResolveOutcome,
    RowError,
    RowErrorCode,
    Source,
    Term,
    TermStatus,
)
from .native import NativeLoader, native_load, native_resolve
from .parity import (
    ParityMismatch,
    parity_check,
    randomized_parity_report,
    run_random_parity,
)
from .registry import RegistryMetrics, VocabRegistry
from .snapshot import GraphReport, VocabSnapshot

__version__ = "1.0.0"

__all__ = [
    "AliasEdge",
    "BatchSession",
    "BenchmarkResult",
    "CallbackContext",
    "CallbackDispatcher",
    "ContextViolation",
    "Errata",
    "GraphReport",
    "LoadReport",
    "NativeLoader",
    "ParityMismatch",
    "ProcessingStats",
    "RegistryMetrics",
    "ResolveCode",
    "ResolveOutcome",
    "RowContext",
    "RowError",
    "RowErrorCode",
    "RowResult",
    "Source",
    "Term",
    "TermStatus",
    "VocabBatchClosed",
    "VocabError",
    "VocabRegistry",
    "VocabSnapshot",
    "VocabVersionNotFound",
    "build_corpus",
    "category_context_rule",
    "native_load",
    "native_resolve",
    "parity_check",
    "randomized_parity_report",
    "required_fields_rule",
    "run_benchmark",
    "run_random_parity",
    "Vocabulary",
    "VocabularyStore",
    "VocabularyRegistry",
    "VocabStore",
    "Glossary",
    "GlossarySnapshot",
    "VersionedVocabulary",
    "VocabularyVersion",
    "VocabVersion",
    "AliasResolver",
    "Resolver",
    "VocabLoader",
    "BatchLoader",
    "VocabBatch",
    "LoadResult",
    "BatchResult",
    "VocabMetrics",
    "Metrics",
    "Resolution",
    "ResolveResult",
    "RowValidationError",
    "VocabularyError",
    "VersionNotFound",
    "assert_parity",
    "differential_parity_check",
    "native_load_rows",
    "build_vocabulary",
]

# Conventional alternative names for the same public API. The core design is
# registry (immutable versions) -> pinned snapshot (graph resolution) ->
# BatchSession (row loading, errors, callbacks, context checks).
Vocabulary = VocabRegistry
VocabularyStore = VocabRegistry
VocabularyRegistry = VocabRegistry
VocabStore = VocabRegistry
Glossary = VocabRegistry
GlossarySnapshot = VocabSnapshot
VersionedVocabulary = VocabSnapshot
VocabularyVersion = VocabSnapshot
VocabVersion = VocabSnapshot
AliasResolver = VocabSnapshot
Resolver = VocabSnapshot
VocabLoader = BatchSession
BatchLoader = BatchSession
VocabBatch = BatchSession
LoadResult = LoadReport
BatchResult = LoadReport
VocabMetrics = ProcessingStats
Metrics = ProcessingStats
Resolution = ResolveOutcome
ResolveResult = ResolveOutcome
RowValidationError = RowError
VocabularyError = VocabError
VersionNotFound = VocabVersionNotFound

assert_parity = parity_check
differential_parity_check = parity_check
native_load_rows = native_load
build_vocabulary = VocabSnapshot.build
