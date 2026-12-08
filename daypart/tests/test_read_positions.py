"""Acceptance observes which row positions MessagePack actually reads: a full
recompute scans the whole stream, while a local calibration change re-reads
only the rows of the affected days."""

import os

from daypart import DAY_MS


def test_full_recompute_reads_whole_stream_incremental_reads_only_affected(env):
    pipe, samples, anchors, publisher = env
    # two devices x two boots, 250 rows each, one day per boot segment
    for boot in range(2):
        for c in range(250):
            samples.append(["a", boot, c, c])
            samples.append(["b", boot, c, c])
    for dev in ("a", "b"):
        for boot in range(2):
            anchors.append([dev, boot, 0, DAY_MS * (boot * 2 + (dev == "b")) + 1, 1])
    pipe.full_recompute()

    total_size = os.path.getsize(samples.path)
    full_reads = samples.read_log[-1:]
    assert full_reads == [(0, total_size)]  # one sequential scan, every byte

    # a single local order changes one segment of one device
    samples.reset_read_log()
    pipe.submit_anchors([["a", 0, 0, DAY_MS * 10 + 1, 2]])

    read_offsets = [off for off, _ in samples.read_log]
    seg_rows = set(pipe.segments[pipe.seg_by_key[("a", 0)]].rows)
    day10_rows = set(pipe.day_index[10])
    # every byte read belongs to a row of the single affected day partition
    assert read_offsets
    assert set(read_offsets) <= {samples.offsets[rn] for rn in day10_rows}
    # nothing read from the untouched segments
    untouched = set(range(len(samples.offsets))) - (seg_rows | day10_rows)
    assert not (set(read_offsets) & {samples.offsets[rn] for rn in untouched})
    # and it is a small fraction of the whole stream
    assert sum(length for _, length in samples.read_log) < total_size // 2


def test_read_rows_at_returns_exact_rows(env):
    pipe, samples, anchors, publisher = env
    rows = [["dev", 0, c, f"v{c}"] for c in range(20)]
    samples.extend(rows)
    picked = [3, 7, 11]
    assert samples.read_rows_at(picked) == [rows[i] for i in picked]
    assert [off for off, _ in samples.read_log] == [samples.offsets[i] for i in picked]
