"""Performance and memory gates for the incremental vocabulary workflow.

Scenario from the task: 100,000 vocabulary entries, only two entries receive
errata while an old batch keeps using version v1. The incremental new-batch
preparation (sparse derived version + pinned batch) must take well under one
third of a full 100k-entry reorganization median, and the incremental path's
new peak memory must stay below 64 MiB.
"""

from __future__ import annotations

import gc
import time
import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass, field
from statistics import median
from typing import Any

from .batch import BatchSession
from .registry import VocabRegistry
from .snapshot import VocabSnapshot

ENTRY_COUNT = 100_000
ERRATA_INDICES = (12_345, 87_654)
MAX_ADDED_PEAK_MIB = 64.0
RATIO_LIMIT = 1.0 / 3.0


def build_corpus(entry_count: int = ENTRY_COUNT, seed: int = 20261209) -> list[dict[str, Any]]:
    """Deterministic 100k-entry material vocabulary with two aliases each."""
    entries: list[dict[str, Any]] = []
    for index in range(entry_count):
        source = "factory" if index % 3 == 0 else "oem"
        entries.append(
            {
                "term_id": f"MAT-{index:07d}",
                "canonical": f"标准物料-{index:07d}",
                "source": source,
                "category": f"cat-{index % 7}",
                "aliases": [f"ALIAS-{index:07d}", f"俗称-{index:07d}"],
            }
        )
    return entries


def errata_changes(entries: list[dict[str, Any]], indices: tuple[int, ...] | None = None) -> list[dict[str, Any]]:
    """Produce the two corrected entries for the errata scenario."""
    if indices is None:
        count = len(entries)
        indices = (max(1, count // 8), max(2, count * 7 // 8))
    changes: list[dict[str, Any]] = []
    for correction_number, index in enumerate(indices):
        original = entries[index]
        corrected = dict(original)
        corrected["canonical"] = f"{original['canonical']}-勘误{correction_number + 1}"
        corrected["aliases"] = list(original["aliases"]) + [f"ERRATA-{correction_number + 1:02d}-FIX"]
        changes.append(corrected)
    return changes


def _time_ms(function: Callable[[], Any], repeats: int) -> tuple[float, list[float]]:
    samples: list[float] = []
    for _ in range(repeats):
        started = time.perf_counter()
        function()
        samples.append((time.perf_counter() - started) * 1000.0)
    return median(samples), samples


def measure_added_peak_mib(scenario: Callable[[], Any]) -> float:
    """Measure the high-water mark of NEW traced memory during ``scenario``.

    Tracing starts before the window; the peak is reported relative to the
    currently traced allocation at the reset point so resident baseline (the
    100k base version and the kept-alive old batch) is excluded.
    """
    gc.collect()
    tracemalloc.start(1)
    try:
        base_current, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        scenario()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return max(0.0, peak - base_current) / (1024 * 1024)


@dataclass(slots=True)
class BenchmarkResult:
    entry_count: int
    errata_count: int
    timing_repeats: int
    full_reorg_median_ms: float
    full_reorg_samples_ms: list[float]
    incremental_prepare_median_ms: float
    incremental_samples_ms: list[float]
    ratio_incremental_over_full: float
    ratio_gate_passed: bool
    new_batch_cold_load_median_ms: float
    new_batch_load_samples_ms: list[float]
    new_batch_throughput_rows_per_second: float
    streaming_rows: int
    added_peak_mib: float
    memory_gate_passed: bool
    cache_entries: int
    registry_report: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "entry_count": self.entry_count,
            "errata_count": self.errata_count,
            "timing_repeats": self.timing_repeats,
            "full_reorg_median_ms": round(self.full_reorg_median_ms, 3),
            "incremental_prepare_median_ms": round(self.incremental_prepare_median_ms, 4),
            "ratio_incremental_over_full": round(self.ratio_incremental_over_full, 5),
            "ratio_limit": round(RATIO_LIMIT, 4),
            "ratio_gate_passed": self.ratio_gate_passed,
            "new_batch_cold_load_median_ms": round(self.new_batch_cold_load_median_ms, 3),
            "new_batch_throughput_rows_per_second": round(self.new_batch_throughput_rows_per_second, 1),
            "streaming_rows": self.streaming_rows,
            "added_peak_mib": round(self.added_peak_mib, 2),
            "memory_limit_mib": MAX_ADDED_PEAK_MIB,
            "memory_gate_passed": self.memory_gate_passed,
            "incremental_cache_entries": self.cache_entries,
            "registry": self.registry_report,
        }

    def print_report(self) -> None:
        data = self.as_dict()
        print("=== material_vocab 100k errata benchmark ===")
        for key, value in data.items():
            if key in ("full_reorg_samples_ms", "incremental_samples_ms", "new_batch_load_samples_ms", "registry"):
                continue
            print(f"{key}: {value}")
        print(f"full_reorg samples ms: {[round(v, 2) for v in self.full_reorg_samples_ms]}")
        print(f"incremental samples ms: {[round(v, 4) for v in self.incremental_samples_ms]}")
        print(f"cold load samples ms: {[round(v, 2) for v in self.new_batch_load_samples_ms]}")


def _row_stream(entries: list[dict[str, Any]]):
    for index in range(len(entries)):
        yield {"row_index": index, "material_alias": entries[index]["aliases"][0]}


def run_benchmark(
    *,
    entry_count: int = ENTRY_COUNT,
    timing_repeats: int = 7,
    load_repeats: int = 3,
    measure_memory: bool = True,
) -> BenchmarkResult:
    entries = build_corpus(entry_count)
    changes = errata_changes(entries)

    full_median, full_samples = _time_ms(
        lambda: VocabSnapshot.build("full-reorg", entries), timing_repeats
    )

    registry = VocabRegistry()
    v1 = registry.publish("v1", entries)
    old_batch = registry.create_batch(version_id="v1", batch_id="old-batch-still-in-use",
                                      alias_field="material_alias")
    warm_rows = [{"material_alias": entries[index]["aliases"][0]} for index in range(min(2000, entry_count))]
    old_report = old_batch.load(warm_rows)
    assert old_report.failed == 0

    inc_median, inc_samples = _time_ms(
        lambda: BatchSession(
            v1.derive_errata(f"inc-{time.perf_counter_ns()}", changes),
            batch_id="new-batch-prepare",
            alias_field="material_alias",
        ),
        timing_repeats,
    )

    load_samples: list[float] = []
    throughput = 0.0
    cache_entries = 0
    streaming_rows = 0

    def cold_new_batch_load() -> None:
        nonlocal throughput, cache_entries, streaming_rows
        snapshot = v1.derive_errata(f"cold-{time.perf_counter_ns()}", changes)
        batch = BatchSession(snapshot, batch_id="new-batch-cold", alias_field="material_alias")
        started = time.perf_counter()
        report = batch.load(_row_stream(entries))
        elapsed = time.perf_counter() - started
        load_samples.append(elapsed * 1000.0)
        throughput = entry_count / elapsed
        cache_entries = snapshot.cache_info()["entries"]
        streaming_rows = report.total
        assert report.failed == 0, [error.to_dict() for error in report.errors[:3]]

    for _ in range(load_repeats):
        cold_new_batch_load()
    load_median = median(load_samples)

    added_peak_mib = 0.0
    if measure_memory:
        def memory_scenario() -> None:
            snapshot = v1.derive_errata("mem-v2", changes)
            batch = BatchSession(snapshot, batch_id="new-batch-mem", alias_field="material_alias")
            count = 0
            for result in batch.iter_load(_row_stream(entries)):
                count += 1
                assert result.ok
            assert count == entry_count

        added_peak_mib = measure_added_peak_mib(memory_scenario)

    ratio = inc_median / full_median if full_median > 0 else float("inf")
    result = BenchmarkResult(
        entry_count=entry_count,
        errata_count=len(changes),
        timing_repeats=timing_repeats,
        full_reorg_median_ms=full_median,
        full_reorg_samples_ms=full_samples,
        incremental_prepare_median_ms=inc_median,
        incremental_samples_ms=inc_samples,
        ratio_incremental_over_full=ratio,
        ratio_gate_passed=ratio < RATIO_LIMIT,
        new_batch_cold_load_median_ms=load_median,
        new_batch_load_samples_ms=load_samples,
        new_batch_throughput_rows_per_second=throughput,
        streaming_rows=streaming_rows,
        added_peak_mib=added_peak_mib,
        memory_gate_passed=added_peak_mib < MAX_ADDED_PEAK_MIB,
        cache_entries=cache_entries,
        registry_report=registry.throughput_report(),
    )
    return result
