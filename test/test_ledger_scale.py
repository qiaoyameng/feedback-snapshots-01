"""Real-I/O scale regression on a 256 MiB legacy archive.

The test writes a genuine ~256 MiB archive (override with
``LEDGER_SCALE_MIB``), republishes it, picks ten random keys and proves with
actual metered file reads that:

* reverse lookup touches less than one tenth of a sequential scan;
* legacy bytes unrelated to the ten keys (and unrelated to the required
  signature evidence) are never read;
* the streaming builder and the lookup path each stay within a 32 MiB
  Python allocation increase.
"""

import os
import random
import tracemalloc

import msgpack
import pytest

from msgpack.ledger import (
    IOBudget,
    Journal,
    Keychain,
    Publication,
    Publisher,
    Signer,
)

SIGNER = Signer("k1", b"scale-secret")
KEYCHAIN = Keychain([("k1", b"scale-secret")])
MEMORY_LIMIT = 32 * 1024 * 1024
UNIQUE_KEYS = 1000
KEY_SUFFIX = "x" * 128
# Real monthly entries carry a memo; padding with one keeps the archive at a
# genuine 256 MiB without inflating the number of MessagePack records.
MEMO = "m" * 800


def _target_bytes():
    return int(os.environ.get("LEDGER_SCALE_MIB", "256")) * 1024 * 1024


def _write_large_shard(path, target_bytes, start_counter):
    packer = msgpack.Packer(use_bin_type=True)
    counter = start_counter
    with open(path, "wb") as stream:
        while stream.tell() < target_bytes:
            key = f"acct-{counter % UNIQUE_KEYS:04d}-{KEY_SUFFIX}"
            if counter % 2:
                amount = counter % 1_000_000
            else:
                amount = f"{(counter % 1_000_000) / 100:.2f}"
            stream.write(packer.pack({"k": key, "a": amount, "m": MEMO}))
            counter += 1
        stream.flush()
        os.fsync(stream.fileno())
    return counter


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _covered_bytes(intervals, file_size):
    return sum(end - start for start, end in _merge_intervals(intervals))


@pytest.mark.skipif(
    os.environ.get("LEDGER_SKIP_SCALE") == "1",
    reason="set LEDGER_SKIP_SCALE=1 to skip the 256 MiB I/O test",
)
def test_256mib_ten_key_lookup_io_and_memory_budget(tmp_path):
    target_bytes = _target_bytes()
    first = os.path.join(tmp_path, "phys-a.mpk")
    second = os.path.join(tmp_path, "phys-b.mpk")
    half = target_bytes // 2
    counter = _write_large_shard(first, half, 0)
    _write_large_shard(second, target_bytes - half, counter)
    source_sizes = {name: os.path.getsize(path) for path, name in (
        (first, "phys-a"),
        (second, "phys-b"),
    )}
    sequential_scan = sum(source_sizes.values())
    assert sequential_scan >= target_bytes

    root = os.path.join(tmp_path, "pub")
    journal = Journal(os.path.join(tmp_path, "journal.mpk"), SIGNER)
    publisher = Publisher(
        root,
        [(first, "phys-a"), (second, "phys-b")],
        SIGNER,
        shard_target_bytes=32 * 1024 * 1024,
    )

    tracemalloc.start()
    tracemalloc.reset_peak()
    publisher.publish(journal)
    _, build_peak = tracemalloc.get_traced_memory()
    assert build_peak < MEMORY_LIMIT, (
        f"builder peak {build_peak} bytes exceeds 32 MiB"
    )

    budget = IOBudget()
    publication = Publication.open(root, KEYCHAIN, budget)
    rng = random.Random(20261209)
    sampled_keys = []
    seen = set()
    while len(sampled_keys) < 10:
        key = f"acct-{rng.randrange(UNIQUE_KEYS):04d}-{KEY_SUFFIX}"
        if key not in seen:
            seen.add(key)
            sampled_keys.append(key)
    assert len(sampled_keys) == 10

    tracemalloc.reset_peak()
    results = [publication.lookup(key) for key in sampled_keys]
    _, lookup_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert lookup_peak < MEMORY_LIMIT, (
        f"lookup peak {lookup_peak} bytes exceeds 32 MiB"
    )

    assert budget.bytes_read < sequential_scan // 10, (
        f"read {budget.bytes_read} bytes for ten lookups, "
        f"one tenth of a scan is {sequential_scan // 10}"
    )

    adopted_sources = {result.adopted["src"] for result in results}
    for shard_id in adopted_sources:
        label = f"legacy:{shard_id}"
        intervals = budget.intervals(label)
        touched = _covered_bytes(intervals, source_sizes[shard_id])
        assert touched < source_sizes[shard_id] // 100, (
            f"lookup touched {touched} bytes of {shard_id}"
        )
        untouched = source_sizes[shard_id] - touched
        assert untouched > source_sizes[shard_id] * 0.99

        expected_bases = sorted(
            (
                result.adopted["off"],
                result.adopted["off"] + result.adopted["len"],
            )
            for result in results
            if result.adopted["src"] == shard_id
        )
        assert _merge_intervals(intervals) == _merge_intervals(expected_bases), (
            f"reads on {shard_id} are not limited to the required credential bytes"
        )

    for result in results:
        label = f"legacy:{result.adopted['src']}"
        needed = (result.adopted["off"], result.adopted["off"] + result.adopted["len"])
        assert budget.was_read(label, needed[0], needed[1])
        assert result.cents >= 0
        assert result.yuan_text
        assert result.occurrences

    for result in results:
        adopted = result.adopted
        shard_label = f"shard:{adopted['vol']}"
        shard_intervals = budget.intervals(shard_label)
        assert shard_intervals
        frame_size = os.path.getsize(
            os.path.join(root, adopted["vol_file"] + ".frame")
        )
        assert _covered_bytes(shard_intervals, frame_size) < frame_size // 100

    events = journal.events()
    assert len([event for event in events if event["type"] == "publication.sealed"]) == 1

    print(
        "\nscale metrics: "
        f"archive={sequential_scan} bytes, "
        f"builder_peak={build_peak} bytes, "
        f"lookup_peak={lookup_peak} bytes, "
        f"ten_lookup_reads={budget.bytes_read} bytes, "
        f"read_vs_scan={budget.bytes_read / sequential_scan:.4%}, "
        f"read_calls={budget.read_calls}"
    )
