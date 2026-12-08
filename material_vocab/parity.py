"""Differential parity between the optimized engine and the native loader."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .batch import BatchSession, LoadReport
from .native import native_load
from .snapshot import VocabSnapshot


class ParityMismatch(AssertionError):
    """Raised when engine and native loading disagree."""

    def __init__(self, mismatches: list[dict[str, Any]]) -> None:
        self.mismatches = mismatches
        super().__init__(f"{len(mismatches)} parity mismatch(es): {mismatches[:3]}")


def normalize_engine_report(report: LoadReport) -> dict[str, Any]:
    return {
        "total": report.total,
        "results": [
            {
                "row_index": result.row_index,
                "position": result.position,
                "alias": result.alias,
                "ok": result.ok,
                "code": result.outcome.code if result.outcome is not None else (
                    result.errors[0].code if result.errors else "unknown"
                ),
                "canonical_id": result.canonical_id,
                "chain": tuple(result.outcome.chain) if result.outcome is not None else (),
                "cycle": result.outcome.cycle if result.outcome is not None else None,
                "hops": result.outcome.hops if result.outcome is not None else 0,
            }
            for result in report.results
        ],
        "errors": [
            {
                "row_index": error.row_index,
                "position": error.position,
                "code": error.code,
                "alias": error.alias,
                "chain": tuple(error.chain),
                "cycle": error.cycle,
                "canonical_id": error.canonical_id,
            }
            for error in report.errors
            if error.rule is None and error.code not in ("context_check_failed", "context_validator_error", "callback_error")
        ],
    }


def compare_reports(engine_report: LoadReport, native_result: Mapping[str, Any]) -> list[dict[str, Any]]:
    engine = normalize_engine_report(engine_report)
    mismatches: list[dict[str, Any]] = []
    if engine["total"] != native_result["total"]:
        mismatches.append({"kind": "total", "engine": engine["total"], "native": native_result["total"]})
    engine_rows = {row["row_index"]: row for row in engine["results"]}
    native_rows = {row["row_index"]: row for row in native_result["results"]}
    for index in sorted(set(engine_rows) | set(native_rows)):
        expected = native_rows.get(index)
        actual = engine_rows.get(index)
        if expected is None or actual is None:
            mismatches.append({"kind": "missing_row", "row_index": index, "engine": actual, "native": expected})
            continue
        for key in ("ok", "code", "canonical_id", "chain", "cycle"):
            if actual.get(key) != expected.get(key):
                mismatches.append(
                    {"kind": "field", "row_index": index, "field": key,
                     "engine": actual.get(key), "native": expected.get(key)}
                )
    engine_errors = {(error["row_index"], error["code"]) for error in engine["errors"]}
    native_errors = {(error["row_index"], error["code"]) for error in native_result["errors"]}
    if engine_errors != native_errors:
        mismatches.append({"kind": "error_set", "engine": sorted(engine_errors), "native": sorted(native_errors)})
    return mismatches


def parity_check(
    rows: Sequence[Mapping[str, Any]],
    data: Mapping[str, Any],
    *,
    preference: Sequence[str] | None = None,
    alias_field: str | None = "alias",
    snapshot: VocabSnapshot | None = None,
) -> dict[str, Any]:
    """Run both loaders on the same rows/data and assert identical outcomes."""
    pref = preference or ("factory", "oem", "common")
    snap = snapshot or VocabSnapshot.build("parity", data.get("terms", ()), data.get("edges", ()))
    batch = BatchSession(snap, source_preference=pref, alias_field=alias_field)
    report = batch.load(rows)
    native_result = native_load(rows, data, preference=pref, alias_key=alias_field)
    mismatches = compare_reports(report, native_result)
    if mismatches:
        raise ParityMismatch(mismatches)
    return {"rows": len(rows), "errors": len(native_result["errors"]), "mismatches": 0}


def random_corpus(rng: random.Random, term_count: int = 10, row_count: int = 60) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Generate a small but graph-rich vocabulary and incoming rows."""
    statuses = ["active", "active", "active", "deprecated", "void"]
    sources = ["common", "oem", "factory"]
    terms: list[dict[str, Any]] = []
    name_pool: list[str] = []
    for term_index in range(term_count):
        term_id = f"T{term_index:03d}"
        canonical = f"CW-{term_index:03d}"
        name_pool.append(canonical)
        alias_count = rng.randint(1, 3)
        aliases = [f"A{term_index:03d}-{alias_index}" for alias_index in range(alias_count)]
        name_pool.extend(aliases)
        terms.append(
            {
                "term_id": term_id,
                "canonical": canonical,
                "status": rng.choice(statuses),
                "source": rng.choice(sources),
                "aliases": aliases,
                "category": rng.choice(["cat-a", "cat-b", None]),
                "replacement": f"T{rng.randrange(term_count):03d}" if rng.random() < 0.3 else None,
            }
        )
    edges: list[dict[str, Any]] = []
    for _ in range(rng.randint(2, 8)):
        edges.append(
            {
                "alias": rng.choice(name_pool),
                "target": rng.choice(name_pool + [f"GHOST-{rng.randrange(5)}"]),
                "source": rng.choice(sources),
                "priority": rng.choice([0, 50, 100]),
            }
        )
    # Force a few explicit cycles and self loops.
    if term_count >= 3:
        edges.append({"alias": "CYCLE-X", "target": "CYCLE-Y", "source": "common"})
        edges.append({"alias": "CYCLE-Y", "target": "CYCLE-X", "source": "common"})
        edges.append({"alias": "SELF", "target": "SELF", "source": "common"})
    row_names = name_pool + ["UNKNOWN-1", "UNKNOWN-2", "GHOST-0", "", "CYCLE-X", "SELF"]
    rows = [{"row_id": index, "alias": rng.choice(row_names), "category": rng.choice(["cat-a", "cat-b", "cat-c"])}
            for index in range(row_count)]
    return {"terms": terms, "edges": edges}, rows


@dataclass(slots=True)
class ParityReport:
    trials: int = 0
    rows_compared: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"trials": self.trials, "rows_compared": self.rows_compared, "failures": self.failures[:10]}


def run_random_parity(seed: int = 20261209, trials: int = 120) -> ParityReport:
    report = ParityReport()
    for trial in range(trials):
        rng = random.Random(seed + trial)
        data, rows = random_corpus(rng)
        preference = rng.choice([("factory", "oem", "common"), ("oem", "factory", "common"), ("common",)])
        try:
            parity_check(rows, data, preference=preference)
        except ParityMismatch as exc:
            report.failures.append({"trial": trial, "mismatches": exc.mismatches[:5]})
        else:
            report.trials += 1
            report.rows_compared += len(rows)
    return report


def randomized_parity_report(seed: int = 20261209, trials: int = 120) -> dict[str, Any]:
    result = run_random_parity(seed=seed, trials=trials)
    return result.as_dict()
