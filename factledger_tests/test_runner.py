"""Fan-in runners: independent watcher progress and delayed-listener isolation."""

from __future__ import annotations

import time

import pytest

from fact_table import FactTable
from fact_table.runner import AsyncWatchRunner, WatchRunner, WatchSpec
from fact_table.sources import (
    AsyncScriptedChangeStream,
    DelayGate,
    ScriptedChangeLog,
    make_change,
)


def _log(prefix: str, coll: str, count: int, *, seq_offset: int = 0) -> ScriptedChangeLog:
    log = ScriptedChangeLog()
    for index in range(1, count + 1):
        seq = seq_offset + index
        log.add(
            make_change(
                seq,
                "insert",
                db="runtime",
                coll=coll,
                document_key={"_id": f"{prefix}-{index}"},
                full_document={"_id": f"{prefix}-{index}", "i": index},
                origin_id=f"{prefix}-origin-{index}",
            )
        )
    return log


def test_threaded_runner_processes_both_watchers(tmp_path) -> None:
    table = FactTable(path=tmp_path / "runner.sqlite3")
    first_log = _log("a", "coll_a", 1_000)
    second_log = _log("b", "coll_b", 1_000, seq_offset=10_000)
    runner = WatchRunner(
        table,
        [
            WatchSpec(
                "w-a",
                first_log.open_stream("w-a", db="runtime", coll="coll_a"),
                kind="collection",
                db="runtime",
                coll="coll_a",
                batch_size=250,
            ),
            WatchSpec(
                "w-b",
                second_log.open_stream("w-b", db="runtime", coll="coll_b"),
                kind="collection",
                db="runtime",
                coll="coll_b",
                batch_size=250,
            ),
        ],
    )
    runner.start()
    assert runner.wait_drained(timeout=30)
    runner.stop(join_timeout=10)

    stats = runner.stats()
    assert stats["w-a"].error is None and stats["w-b"].error is None
    assert stats["w-a"].confirmed == 1_000
    assert stats["w-b"].confirmed == 1_000
    assert table.fact_count(coll="coll_a") == 1_000
    assert table.fact_count(coll="coll_b") == 1_000
    table.close()


def test_delayed_watcher_does_not_block_gap_free_fast_path(tmp_path) -> None:
    table = FactTable(path=tmp_path / "delay.sqlite3")
    fast_count = 20_000
    fast_log = _log("fast", "fast_line", fast_count)
    slow_log = _log("slow", "slow_line", 200, seq_offset=50_000)
    gate = DelayGate(delay_seconds=0.8)

    runner = WatchRunner(
        table,
        [
            WatchSpec(
                "fast",
                fast_log.open_stream("fast", db="runtime", coll="fast_line"),
                kind="collection",
                db="runtime",
                coll="fast_line",
                batch_size=2_000,
                poll_interval=0.001,
            ),
            WatchSpec(
                "slow",
                slow_log.open_stream("slow", db="runtime", coll="slow_line", gate=gate),
                kind="collection",
                db="runtime",
                coll="slow_line",
                batch_size=100,
                poll_interval=0.001,
            ),
        ],
    )
    start_clock = time.perf_counter()
    runner.start()

    deadline = time.monotonic() + 30
    fast_elapsed: float | None = None
    while time.monotonic() < deadline:
        if table.fact_count(coll="fast_line") == fast_count:
            fast_elapsed = time.perf_counter() - start_clock
            break
        time.sleep(0.01)

    assert fast_elapsed is not None, "fast path did not reach full count in time"
    assert fast_elapsed < 10.0, f"fast path took {fast_elapsed:.2f}s while slow was gated"
    gate.release()
    assert runner.wait_drained(timeout=30)
    runner.stop(join_timeout=10)

    assert table.fact_count(coll="fast_line") == fast_count
    assert table.fact_count(coll="slow_line") == 200
    assert runner.stats()["slow"].error is None
    table.close()


@pytest.mark.asyncio
async def test_async_runner_processes_stream(tmp_path) -> None:
    table = FactTable(path=tmp_path / "async.sqlite3")
    log = _log("async", "async_coll", 500)
    stream = AsyncScriptedChangeStream.open(log, "async-w", db="runtime", coll="async_coll")
    runner = AsyncWatchRunner(
        table,
        [
            WatchSpec(
                "async-w",
                stream,
                kind="collection",
                db="runtime",
                coll="async_coll",
                batch_size=100,
            )
        ],
    )
    runner.start()
    assert await runner.wait_drained(timeout=30)
    await runner.stop()
    stats = runner.stats()
    assert stats["async-w"].error is None
    assert stats["async-w"].confirmed == 500
    assert table.fact_count(coll="async_coll") == 500
    table.close()
