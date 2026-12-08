"""Regression tests for the pure-Python (msgpack.fallback) streaming unpacker.

Covers the GSB1109-PERSONAL-62914 scenarios:

* deep (1200-level) legal trees decode consistently through ``unpack``,
  ``skip`` and the header readers with an explicit nesting cap;
* chunked feeding and resume keep real ``tell()`` positions and fire
  container hooks exactly once;
* a 192 MiB only-forward body can be skipped with bounded memory while the
  following object still decodes and input is consumed once;
* rejecting an over-limit message leaves observable, consistent state and a
  later independently archived message can still be read;
* shallow wire bytes, duplicate-key resolution and callback ordering stay
  compatible with the historical fallback behaviour.
"""

import gc
import struct
import tracemalloc

import pytest

from msgpack import OutOfData, Packer, Unpacker, fallback, packb
from msgpack.exceptions import StackError

DEPTH = 1200
BIG_BODY = 192 * 1024 * 1024
MEMORY_LIMIT = 24 * 1024 * 1024


def deep_chain(depth=DEPTH, core=b"\xc0"):
    # Each 0x91 is a fixarray(len=1) header, so depth nested containers cost
    # exactly one byte per level.
    return b"\x91" * depth + core


def assert_chain(obj, depth, core=None):
    for _ in range(depth):
        assert isinstance(obj, (list, tuple)) and len(obj) == 1
        obj = obj[0]
    if core is not None:
        assert obj == core
    else:
        assert obj is None


def drive_method(unpacker, data, method, chunk_size, **kwargs):
    """Feed ``data`` in chunks, resuming the same method across OutOfData."""
    result = None
    for start in range(0, len(data), chunk_size):
        unpacker.feed(data[start : start + chunk_size])
        try:
            result = getattr(unpacker, method)(**kwargs)
            return result
        except OutOfData:
            continue
    return getattr(unpacker, method)(**kwargs)


class CountingReader:
    """Only-forward file-like that returns short reads and counts bytes."""

    def __init__(self, data, chunk_size=256 * 1024):
        self.data = data
        self.chunk_size = chunk_size
        self.pos = 0
        self.bytes_read = 0

    def read(self, n=-1):
        if n is None or n < 0:
            chunk = self.data[self.pos :]
        else:
            chunk = self.data[self.pos : self.pos + min(n, self.chunk_size)]
        self.pos += len(chunk)
        self.bytes_read += len(chunk)
        return chunk


# ---------------------------------------------------------------------------
# Depth consistency
# ---------------------------------------------------------------------------


def test_deep_1200_default_settings():
    data = deep_chain(DEPTH)
    result = fallback.unpackb(data)
    assert_chain(result, DEPTH)

    unpacker = Unpacker()
    unpacker.feed(data)
    assert_chain(unpacker.unpack(), DEPTH)
    assert unpacker.tell() == len(data)

    skipper = Unpacker()
    skipper.feed(data)
    skipper.skip()
    assert skipper.tell() == len(data)


@pytest.mark.parametrize("method", ["unpack", "skip"])
def test_deep_1200_explicit_cap_entries(method):
    data = deep_chain(DEPTH)
    unpacker = Unpacker(max_depth=4096)
    unpacker.feed(data)
    getattr(unpacker, method)()
    assert unpacker.tell() == len(data)


def test_deep_1200_header_first_then_children():
    data = deep_chain(DEPTH, core=b"\x01")
    unpacker = Unpacker(max_depth=4096)
    unpacker.feed(data)
    assert unpacker.read_array_header() == 1
    assert unpacker.tell() == 1
    assert_chain(unpacker.unpack(), DEPTH - 1, core=1)
    assert unpacker.tell() == len(data)


def test_depth_cap_boundary_is_inclusive():
    data_1200 = deep_chain(1200)
    ok = Unpacker(max_depth=1200)
    ok.feed(data_1200)
    ok.skip()

    too_deep = Unpacker(max_depth=1200)
    too_deep.feed(deep_chain(1201))
    with pytest.raises(StackError):
        too_deep.skip()

    # The stock guard still rejects a 3000-level declaration by default.
    with pytest.raises(StackError):
        fallback.unpackb(b"\x91" * 3000)


@pytest.mark.parametrize("method", ["unpack", "skip"])
def test_depth_cap_reproduced_under_chunked_feeding(method):
    unpacker = Unpacker(max_depth=64)
    data = deep_chain(DEPTH)
    for start in range(0, len(data), 7):
        unpacker.feed(data[start : start + 7])
    with pytest.raises(StackError):
        getattr(unpacker, method)()


def test_packer_accepts_raised_depth_cap():
    old_limit = __import__("sys").getrecursionlimit()
    __import__("sys").setrecursionlimit(max(old_limit, 30000))
    try:
        tree = None
        for _ in range(DEPTH):
            tree = [tree]
        packed = Packer(max_depth=4096).pack(tree)
        assert len(packed) == DEPTH + 1
        unpacker = Unpacker(max_depth=4096)
        unpacker.feed(packed)
        assert_chain(unpacker.unpack(), DEPTH)
    finally:
        __import__("sys").setrecursionlimit(old_limit)


# ---------------------------------------------------------------------------
# Deep branch next to a chunked large bytes value: positions + callbacks
# ---------------------------------------------------------------------------


def _composite(big_size):
    deep = deep_chain(DEPTH, core=b"\x01")
    big_header = b"\xc6" + struct.pack(">I", big_size)
    big_body = b"B" * big_size
    after = packb({"next": True})
    stream = b"\x92" + deep + big_header + big_body + after
    big_end = 1 + len(deep) + len(big_header) + big_size
    return stream, big_end, big_header + big_body, after


def test_composite_chunked_unpack_fires_hooks_once():
    big_size = 4 * 1024 * 1024
    stream, big_end, _big_msg, after = _composite(big_size)
    calls = []

    def list_hook(lst):
        calls.append((len(lst), id(lst)))
        return lst

    unpacker = Unpacker(max_depth=4096, list_hook=list_hook, max_buffer_size=64 * 1024 * 1024)
    # Drive chunk-by-chunk so the shortage/resume path is exercised.
    result = None
    fed = 0
    for start in range(0, len(stream), 256 * 1024):
        chunk = stream[start : start + 256 * 1024]
        unpacker.feed(chunk)
        fed += len(chunk)
        try:
            result = unpacker.unpack()
            break
        except OutOfData:
            continue
    assert isinstance(result, list) and len(result) == 2
    assert unpacker.tell() == big_end
    if fed < len(stream):
        unpacker.feed(stream[fed:])
    assert unpacker.unpack() == {"next": True}
    assert unpacker.tell() == len(stream)
    # 1200 deep containers plus the outer array, each completion exactly once.
    assert len(calls) == DEPTH + 1
    assert len({cid for _n, cid in calls}) == len(calls)


def test_header_first_mixed_unpack_and_skip():
    big_size = 2 * 1024 * 1024
    stream, big_end, big_msg, after = _composite(big_size)
    calls = []
    unpacker = Unpacker(
        max_depth=4096,
        list_hook=lambda lst: calls.append(len(lst)) or lst,
        max_buffer_size=64 * 1024 * 1024,
    )

    unpacker.feed(stream[:1])
    assert unpacker.read_array_header() == 2
    assert unpacker.tell() == 1

    deep_len = DEPTH + 1
    unpacker.feed(stream[1 : 1 + deep_len])
    assert_chain(unpacker.unpack(), DEPTH, core=1)

    big_start = 1 + deep_len
    drive_method(unpacker, stream[big_start:big_end], "skip", 128 * 1024)
    assert unpacker.tell() == big_end

    unpacker.feed(after)
    assert unpacker.unpack() == {"next": True}
    assert len(calls) == DEPTH


def test_mixed_unpack_skip_unpack_messages():
    deep_msg = deep_chain(DEPTH, core=b"\x01")
    big_msg = b"\xc6" + struct.pack(">I", 1024 * 1024) + b"Q" * (1024 * 1024)
    ok_msg = packb([1, 2, 3])
    mixed = deep_msg + big_msg + ok_msg

    unpacker = Unpacker(max_depth=4096, max_buffer_size=64 * 1024 * 1024)
    assert_chain(drive_method(unpacker, deep_msg, "unpack", 4096), DEPTH, core=1)
    assert drive_method(unpacker, big_msg, "skip", 64 * 1024) is None
    assert drive_method(unpacker, ok_msg, "unpack", 4096) == [1, 2, 3]
    assert unpacker.tell() == len(mixed)


# ---------------------------------------------------------------------------
# 192 MiB streaming skip with bounded memory
# ---------------------------------------------------------------------------


@pytest.mark.thread_unsafe(reason="tracemalloc measures process-wide memory")
def test_huge_body_skip_bounded_memory_push():
    ok_msg = packb({"ok": 1})
    blob = b"\xc6" + struct.pack(">I", BIG_BODY) + b"Z" * BIG_BODY + ok_msg
    unpacker = Unpacker(max_buffer_size=256 * 1024 * 1024)

    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        drive_method(unpacker, blob, "skip", 1 << 20)
        _current, peak = tracemalloc.get_traced_memory()
        assert peak - before <= MEMORY_LIMIT, peak - before
        assert unpacker.unpack() == {"ok": 1}
        assert unpacker.tell() == len(blob)
    finally:
        tracemalloc.stop()


@pytest.mark.thread_unsafe(reason="tracemalloc measures process-wide memory")
def test_huge_body_skip_bounded_memory_file_like():
    ok_msg = packb({"ok": 1})
    blob = b"\xc6" + struct.pack(">I", BIG_BODY) + b"Z" * BIG_BODY + ok_msg
    reader = CountingReader(blob)
    unpacker = Unpacker(reader, read_size=64 * 1024, max_buffer_size=256 * 1024 * 1024)

    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        unpacker.skip()
        _current, peak = tracemalloc.get_traced_memory()
        assert peak - before <= MEMORY_LIMIT, peak - before
        assert unpacker.tell() == len(blob) - len(ok_msg)
        assert unpacker.unpack() == {"ok": 1}
        assert reader.bytes_read == len(blob)
        assert reader.pos == len(blob)
    finally:
        tracemalloc.stop()


# ---------------------------------------------------------------------------
# Rejection / consistent state / independent next archive
# ---------------------------------------------------------------------------


def test_reject_overlimit_then_independent_archive():
    good = packb({"archive": "next", "n": 7})
    bad = b"\xdd" + struct.pack(">I", 500) + b"\x00" * 20
    stream = bad + good

    unpacker = Unpacker(max_array_len=10)
    unpacker.feed(stream)
    with pytest.raises(ValueError, match="max_array_len"):
        unpacker.unpack()
    assert 0 <= unpacker.tell() <= len(bad)

    following = Unpacker()
    following.feed(stream[len(bad) :])
    assert following.unpack() == {"archive": "next", "n": 7}


def test_reject_overlimit_file_like_then_independent_archive():
    good = packb({"archive": "next", "n": 7})
    bad = b"\xdc" + struct.pack(">H", 500) + b"\x00" * 20  # array16 declares 500
    stream = bad + good

    reader = CountingReader(stream, chunk_size=7)
    unpacker = Unpacker(reader, max_array_len=10, read_size=4)
    with pytest.raises(ValueError, match="max_array_len"):
        unpacker.unpack()

    following = Unpacker()
    following.feed(stream[len(bad) :])
    assert following.unpack() == {"archive": "next", "n": 7}


def test_chunked_overlimit_declaration_rejects_consistently():
    bad_header = b"\xdd" + struct.pack(">I", 500)
    unpacker = Unpacker(max_array_len=10)
    for byte in bad_header:
        unpacker.feed(bytes([byte]))
    unpacker.feed(b"\x00" * 20)
    with pytest.raises(ValueError, match="max_array_len"):
        unpacker.unpack()


# ---------------------------------------------------------------------------
# Shallow parity contracts
# ---------------------------------------------------------------------------


def test_duplicate_keys_and_callback_order():
    dup = b"\x82\xa1a\x01\xa1a\x02"
    assert fallback.unpackb(dup) == {"a": 2}

    pairs = []
    fallback.unpackb(dup, object_pairs_hook=lambda p: pairs.append(list(p)) or p)
    assert pairs == [[("a", 1), ("a", 2)]]

    order = []

    def list_hook(lst):
        order.append(("list", len(lst)))
        return lst

    def object_hook(obj):
        order.append(("map", tuple(sorted(obj.keys()))))
        return obj

    payload = packb({"a": [1, 2], "b": {"c": [3]}})
    fallback.unpackb(payload, list_hook=list_hook, object_hook=object_hook)
    assert order == [
        ("list", 2),
        ("list", 1),
        ("map", ("c",)),
        ("map", ("a", "b")),
    ]


def test_method_switch_while_incomplete_is_rejected_but_same_method_resumes():
    unpacker = Unpacker()
    unpacker.feed(b"\x92\x01")  # array(2), first child complete
    with pytest.raises(OutOfData):
        unpacker.unpack()
    with pytest.raises(ValueError, match="[Ss]witch"):
        unpacker.skip()
    unpacker.feed(b"\x02")
    assert unpacker.unpack() == [1, 2]


def test_header_mismatch_does_not_consume_position():
    packed = packb(1) + packb("abc")
    unpacker = Unpacker()
    unpacker.feed(packed)
    with pytest.raises(ValueError):
        unpacker.read_array_header()
    assert unpacker.tell() == 0
    assert unpacker.unpack() == 1
    with pytest.raises(ValueError):
        unpacker.read_map_header()
    assert unpacker.unpack() == "abc"
