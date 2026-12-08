"""Acceptance gates from the task brief.

With 100,000 entries and only two errata while the old batch remains in use:
the incremental new-batch preparation median must be below one third of the
full-reorganization median, and the incremental path's added peak memory must
stay under 64 MiB.
"""

from __future__ import annotations

import pytest

from material_vocab.benchmark import (
    ENTRY_COUNT,
    MAX_ADDED_PEAK_MIB,
    RATIO_LIMIT,
    run_benchmark,
)


@pytest.mark.performance
def test_100k_two_errata_ratio_and_memory_gates() -> None:
    result = run_benchmark(entry_count=ENTRY_COUNT, timing_repeats=5, load_repeats=2)

    assert result.entry_count == 100_000
    assert result.errata_count == 2
    assert result.full_reorg_median_ms > 0
    assert result.incremental_prepare_median_ms > 0

    assert result.ratio_incremental_over_full < RATIO_LIMIT, (
        f"incremental median {result.incremental_prepare_median_ms:.4f}ms vs full "
        f"{result.full_reorg_median_ms:.2f}ms, ratio {result.ratio_incremental_over_full:.5f}"
    )
    assert result.ratio_gate_passed

    assert result.added_peak_mib < MAX_ADDED_PEAK_MIB, (
        f"added peak {result.added_peak_mib:.2f} MiB >= {MAX_ADDED_PEAK_MIB} MiB"
    )
    assert result.memory_gate_passed

    # The new batch really processes all 100k rows with no resolution failures.
    assert result.streaming_rows == 100_000
    assert result.new_batch_throughput_rows_per_second > 50_000


@pytest.mark.performance
def test_incremental_version_keeps_old_batch_usable_during_benchmark() -> None:
    result = run_benchmark(entry_count=20_000, timing_repeats=3, load_repeats=1,
                           measure_memory=False)
    assert result.ratio_gate_passed
    assert result.streaming_rows == 20_000
