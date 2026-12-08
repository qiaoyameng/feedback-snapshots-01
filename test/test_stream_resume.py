"""Regression tests for resumable streaming unpacking with hooks.

Feeding a MessagePack value in small chunks used to restart the whole
top-level value on every feed: completed inner container hooks fired again,
already scanned prefixes were re-decoded, and a hook raising the library's
``OutOfData`` on a complete object was mistaken for an ordinary half-packet.
"""

import pytest

from msgpack import OutOfData, Unpacker, packb

pytestmark = pytest.mark.skipif(
    Unpacker.__module__ != "msgpack.fallback",
    reason="the resumable fallback semantics are exercised here",
)


def _nested_stream(n=200, pad=24):
    outer = [{"id": i, "pad": b"x" * pad} for i in range(n)]
    return packb(outer, use_bin_type=True), n


class Recorder:
    def __init__(self):
        self.map_ids = []
        self.list_sizes = []

    def object_hook(self, obj):
        self.map_ids.append(obj["id"])
        return obj

    def list_hook(self, lst):
        self.list_sizes.append(len(lst))
        return lst


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 64])
@pytest.mark.parametrize("drive", ["iter", "drain"])
def test_nested_hooks_fire_once_with_chunked_feeds(chunk, drive):
    data, n = _nested_stream()
    rec = Recorder()
    unpacker = Unpacker(object_hook=rec.object_hook, list_hook=rec.list_hook)
    values = []
    idx = 0
    while idx < len(data):
        unpacker.feed(data[idx : idx + chunk])
        idx += chunk
        if drive == "iter":
            for obj in unpacker:
                values.append(obj)
        else:
            while True:
                try:
                    values.append(unpacker.unpack())
                except OutOfData:
                    break

    assert rec.map_ids == list(range(n))
    assert rec.list_sizes == [n]
    assert len(values) == 1
    assert len(values[0]) == n
    assert unpacker.tell() == len(data)


def test_empty_polls_resume_without_rescanning_or_rerunning_hooks():
    data, n = _nested_stream(n=500, pad=64)
    rec = Recorder()
    unpacker = Unpacker(object_hook=rec.object_hook)
    half = len(data) // 2
    unpacker.feed(data[:half])

    with pytest.raises(OutOfData):
        unpacker.unpack()
    calls_after_prefix = len(rec.map_ids)

    for _ in range(2000):
        with pytest.raises(OutOfData):
            unpacker.unpack()

    assert len(rec.map_ids) == calls_after_prefix

    unpacker.feed(data[half:])
    result = unpacker.unpack()
    assert len(result) == n
    assert rec.map_ids == list(range(n))
    assert unpacker.tell() == len(data)


class BusinessError(Exception):
    pass


def test_hook_business_error_on_complete_object_then_next_message():
    calls = []

    def hook(obj):
        calls.append(obj["seq"])
        if obj["seq"] == 1:
            raise BusinessError("registration rejected")
        return obj

    data = packb({"seq": 1}) + packb({"seq": 2})
    unpacker = Unpacker(object_hook=hook)
    unpacker.feed(data)

    with pytest.raises(BusinessError):
        unpacker.unpack()
    assert calls == [1]

    # The failed-but-complete object is consumed exactly once; the following
    # readable message must not be lost.
    assert unpacker.unpack() == {"seq": 2}
    assert calls == [1, 2]
    assert unpacker.tell() == len(data)


def test_iterator_propagates_hook_outofdata_as_business_error():
    def hook(obj):
        if obj.get("seq") == 1:
            raise OutOfData("hook reports missing registration data")
        return obj

    data = packb({"seq": 1}) + packb({"seq": 2})
    unpacker = Unpacker(object_hook=hook)
    unpacker.feed(data)

    with pytest.raises(OutOfData, match="hook reports"):
        list(unpacker)

    assert unpacker.unpack() == {"seq": 2}
    assert unpacker.tell() == len(data)


def test_chunked_header_read_skip_and_iter_boundaries():
    data = packb([10, 20, 30]) + packb({"k": "v"}) + packb("tail")
    expected_tell = len(packb([10, 20, 30])) + len(packb({"k": "v"})) + len(packb("tail"))

    for chunk in (1, 2, 3, 5):
        unpacker = Unpacker()
        idx = 0

        def feed_one():
            nonlocal idx
            if idx >= len(data):
                return False
            part = data[idx : idx + chunk]
            unpacker.feed(part)
            idx += len(part)
            return True

        def resume(method):
            while True:
                try:
                    return method()
                except OutOfData:
                    if not feed_one():
                        raise

        assert resume(unpacker.read_array_header) == 3
        assert [resume(unpacker.unpack) for _ in range(3)] == [10, 20, 30]
        assert resume(unpacker.read_map_header) == 1
        assert resume(unpacker.unpack) == "k"
        assert resume(unpacker.unpack) == "v"
        resume(unpacker.skip)
        assert unpacker.tell() == expected_tell


def test_switching_methods_while_incomplete_is_rejected():
    unpacker = Unpacker()
    unpacker.feed(b"\xdc\x00")  # array16 header with only one length byte

    with pytest.raises(OutOfData):
        unpacker.read_array_header()

    with pytest.raises(ValueError, match="Cannot switch unpacking methods"):
        unpacker.unpack()

    unpacker.feed(b"\x03")
    assert unpacker.read_array_header() == 3
