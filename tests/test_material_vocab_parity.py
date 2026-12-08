"""Differential parity: optimized engine vs the independent native loader."""

from __future__ import annotations

import random

import pytest

from material_vocab import (
    BatchSession,
    VocabSnapshot,
    native_load,
    run_random_parity,
)
from material_vocab.parity import compare_reports, parity_check, random_corpus


def test_randomized_native_parity_many_trials() -> None:
    report = run_random_parity(seed=62905, trials=150)
    assert report.trials == 150
    assert report.failures == []
    assert report.rows_compared >= 9000


def test_parity_check_accepts_identical_results() -> None:
    data = {
        "terms": [
            {"term_id": "T1", "canonical": "词一", "source": "oem", "aliases": ["A1", "A2"]},
            {"term_id": "T2", "canonical": "词二", "status": "deprecated", "aliases": ["D1"]},
        ],
        "edges": [
            {"alias": "CHAIN1", "target": "A1"},
            {"alias": "CYC1", "target": "CYC2"},
            {"alias": "CYC2", "target": "CYC1"},
        ],
    }
    rows = [
        {"alias": "A1"}, {"alias": "A2"}, {"alias": "CHAIN1"},
        {"alias": "D1"}, {"alias": "CYC1"}, {"alias": "MISSING"}, {"alias": ""},
    ]
    result = parity_check(rows, data)
    assert result["mismatches"] == 0
    assert result["rows"] == 7


def test_engine_and_native_agree_on_every_resolution_code() -> None:
    data, rows = random_corpus(random.Random(4242), term_count=20, row_count=300)
    snapshot = VocabSnapshot.build("parity-codes", data["terms"], data["edges"])
    engine_report = BatchSession(snapshot, alias_field="alias").load(rows)
    native_result = native_load(rows, data, alias_key="alias")
    assert compare_reports(engine_report, native_result) == []
    codes = {row["code"] for row in native_result["results"]}
    assert {"ok", "alias_cycle", "term_deprecated", "alias_not_found"} <= codes


@pytest.mark.parametrize("seed", list(range(20)))
def test_layered_errata_matches_native_on_flattened_version(seed: int) -> None:
    rng = random.Random(9000 + seed)
    data, rows = random_corpus(rng, term_count=rng.randint(6, 16), row_count=120)
    base = VocabSnapshot.build("base", data["terms"], data["edges"])

    changes = []
    for term_index in rng.sample(range(len(data["terms"])), rng.randint(1, 2)):
        changed = dict(data["terms"][term_index])
        changed["canonical"] = f"{changed['canonical']}-ERRATA"
        if rng.random() < 0.5:
            changed["status"] = "deprecated"
        if rng.random() < 0.5:
            changed["aliases"] = list(changed["aliases"]) + [f"FIX-ALIAS-{seed}-{term_index}"]
        changes.append(changed)
    derived = base.derive_errata(f"v2-{seed}", changes)

    flattened = derived.to_data()
    engine_report = BatchSession(derived, alias_field="alias").load(rows)
    native_result = native_load(rows, flattened, alias_key="alias")
    assert compare_reports(engine_report, native_result) == []

    # The base version remains exactly equivalent to its own native load.
    base_report = BatchSession(base, alias_field="alias").load(rows)
    base_native = native_load(rows, data, alias_key="alias")
    assert compare_reports(base_report, base_native) == []


def test_parity_helper_reports_mismatch_instead_of_silent_divergence(monkeypatch) -> None:
    data = {"terms": [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}], "edges": []}
    rows = [{"alias": "A"}]
    snapshot = VocabSnapshot.build("v", data["terms"], data["edges"])

    def divergent_native(rows_arg, data_arg, **kwargs):
        result = native_load(rows_arg, data_arg, **kwargs)
        result["results"][0]["canonical_id"] = "WRONG"
        return result

    import material_vocab.parity as parity_module

    monkeypatch.setattr(parity_module, "native_load", divergent_native)
    with pytest.raises(parity_module.ParityMismatch):
        parity_check(rows, data, snapshot=snapshot)
