"""Scale benchmark for the acceptance limits.

Builds a MessagePack sample store of one million rows (10 devices x 2 boots
x 50k samples) plus one calibration order per boot segment, then measures:

* full recompute time and bytes actually read by the MessagePack unpacker;
* incremental time, added peak memory and read positions when exactly one
  local calibration order changes;
* equality of the incremental result against a fresh full recompute.

Limits: incremental time must be below 30% of a full recompute and the added
peak must stay within 64 MiB.

Run from the repository root:  .venv/bin/python -m daypart.benchmark
"""

from __future__ import annotations

import tempfile
import time
import tracemalloc

from daypart import DAY_MS, Pipeline, Publisher, RowStore

DEVICES = 10
BOOTS = 2
PER_SEGMENT = 50_000
TICK_MS = 1000
TIME_LIMIT_RATIO = 0.30
PEAK_LIMIT_BYTES = 64 * 1024 * 1024
CHANGE = [["dev3", 1, 0, DAY_MS * 999, 2]]  # one local calibration order


def build_stores(tmp: str) -> None:
    samples = RowStore(f"{tmp}/samples.mp")
    anchors = RowStore(f"{tmp}/anchors.mp")
    rows = []
    for dev in range(DEVICES):
        for boot in range(BOOTS):
            base = DAY_MS * (dev * BOOTS + boot)
            for c in range(PER_SEGMENT):
                rows.append([f"dev{dev}", boot, c, c])
            anchors.append([f"dev{dev}", boot, 0, base, 1])
    samples.extend(rows)


def make_pipeline(tmp: str, name: str) -> Pipeline:
    return Pipeline(
        RowStore(f"{tmp}/samples.mp"),
        RowStore(f"{tmp}/anchors.mp"),
        Publisher(f"{tmp}/{name}", signing_key=b"bench-key"),
        tick_ms=TICK_MS,
    )


def day_rows(pipe: Pipeline, day: int) -> list:
    if str(day) not in pipe.publisher.manifest:
        return []
    return pipe.publisher.read_day(day)["rows"]


def main() -> None:
    total = DEVICES * BOOTS * PER_SEGMENT
    tmp = tempfile.mkdtemp(prefix="daypart-bench-")
    print(f"workdir: {tmp} ({total:,} samples)")
    build_stores(tmp)

    pipe = make_pipeline(tmp, "out")
    start = time.perf_counter()
    pipe.full_recompute()
    full_s = time.perf_counter() - start
    full_bytes = sum(length for _, length in pipe.samples.read_log)
    print(
        f"full recompute : {full_s:8.3f} s   read {full_bytes / 2**20:8.1f} MiB "
        f"({len(pipe.samples.read_log)} range(s))"
    )

    # memory run first (tracemalloc skews timings) on a fresh pipeline
    mem_pipe = make_pipeline(tmp, "out-mem")
    mem_pipe.full_recompute()
    tracemalloc.start()
    mem_pipe.submit_anchors(CHANGE)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(f"added peak     : {peak / 2**20:8.1f} MiB during the incremental update")

    # timed incremental run: one local calibration order changes one segment
    pipe.samples.reset_read_log()
    start = time.perf_counter()
    pipe.submit_anchors(CHANGE)
    inc_s = time.perf_counter() - start
    inc_bytes = sum(length for _, length in pipe.samples.read_log)
    print(
        f"incremental    : {inc_s:8.3f} s   read {inc_bytes / 2**20:8.1f} MiB "
        f"({len(pipe.samples.read_log)} row range(s))"
    )

    # the incremental result must equal a fresh full recompute, day by day
    check = make_pipeline(tmp, "out-check")
    check.full_recompute()
    days = set(check.publisher.manifest) | set(pipe.publisher.manifest)
    for day in days:
        assert day_rows(pipe, day) == day_rows(check, day), f"day {day} diverged"
    print(
        f"correctness    : incremental result matches full recompute ({len(days)} day partitions)"
    )

    ratio = inc_s / full_s
    print(
        f"limits         : {ratio:.1%} of full recompute (< {TIME_LIMIT_RATIO:.0%}), "
        f"peak +{peak / 2**20:.1f} MiB (<= 64 MiB)"
    )
    assert ratio < TIME_LIMIT_RATIO, f"incremental too slow: {ratio:.1%} of full"
    assert peak <= PEAK_LIMIT_BYTES, f"added peak too high: {peak / 2**20:.1f} MiB"
    print("benchmark passed")


if __name__ == "__main__":
    main()
