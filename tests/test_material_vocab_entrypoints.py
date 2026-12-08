"""Import-surface checks for the canonical package and compatibility shims."""

from __future__ import annotations

import importlib

import material_vocab
from material_vocab import (
    BatchSession,
    Errata,
    LoadReport,
    VocabSnapshot,
    native_load,
    parity_check,
)

SHIM_MODULES = [
    "vocab",
    "vocabulary",
    "glossary",
    "alias",
    "batch_vocab",
    "solution",
    "task",
    "main",
]

EXPECTED_NAMES = [
    "VocabRegistry",
    "VocabSnapshot",
    "BatchSession",
    "LoadReport",
    "Errata",
    "RowError",
    "RowResult",
    "ResolveOutcome",
    "Term",
    "AliasEdge",
    "ProcessingStats",
    "native_load",
    "native_resolve",
    "parity_check",
    "run_random_parity",
    "category_context_rule",
]


def test_canonical_package_exports_public_api() -> None:
    for name in EXPECTED_NAMES:
        assert hasattr(material_vocab, name), name
    assert material_vocab.__version__


def test_each_compatibility_shim_reexports_canonical_api() -> None:
    for module_name in SHIM_MODULES:
        module = importlib.import_module(module_name)
        for name in ("VocabRegistry", "VocabSnapshot", "BatchSession"):
            assert getattr(module, name) is getattr(material_vocab, name), (module_name, name)


def test_shim_modules_are_usable_for_a_real_load() -> None:
    vocab_module = importlib.import_module("vocab")
    registry = vocab_module.VocabRegistry()
    registry.publish("v1", [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}])
    report = registry.create_batch(alias_field="alias").load([{"alias": "A"}])
    assert report.result_at(0).canonical_id == "T1"
    assert native_load is not None
    assert parity_check is not None
    assert LoadReport is not None and Errata is not None
    assert BatchSession is not None and VocabSnapshot is not None
