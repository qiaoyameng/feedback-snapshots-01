"""Tests for selective projection unpacking (msgpack.fallback)."""

import tracemalloc
from io import BytesIO

import pytest

from msgpack import (
    DUPLICATE_ALL,
    DUPLICATE_FIRST,
    DUPLICATE_LAST,
    OVERLAP_ALL,
    OVERLAP_ANCESTOR,
    OVERLAP_DESCENDANT,
    ExtType,
    OutOfData,
    ProjectedValue,
    packb,
    unpackb,
    unpackb_projected,
)
from msgpack import fallback as fb
from msgpack.fallback import Unpacker

DOC = {
    "id": 7,
    "name": "abc",
    "meta": {"v": 1, "deep": {"x": 99, "flag": True}},
    "items": [10, 20, {"k": "kept", "n": [1, 2, 3]}, 30],
    "blob": b"x" * 100,
}
PATHS = [
    ("id",),
    ("meta", "deep", "x"),
    ("items", 2, "k"),
    ("items", 2, "n", 1),
    ("missing",),
]


def _by_path(results):
    return {r.path: r for r in results}


def test_basic_projection_values():
    packed = packb(DOC)
    results = unpackb_projected(packed, PATHS)
    found = _by_path(results)
    assert found[("id",)].value == 7
    assert found[("meta", "deep", "x")].value == 99
    assert found[("items", 2, "k")].value == "kept"
    assert found[("items", 2, "n", 1)].value == 2
    assert ("missing",) not in found
    assert all(isinstance(r, ProjectedValue) for r in results)
    assert all(r.occurrence == 0 for r in results)


def test_projection_accepts_single_tuple_and_generator():
    packed = packb(DOC)
    single = unpackb_projected(packed, ("id",))
    assert [r.value for r in single] == [7]
    generated = unpackb_projected(packed, (p for p in PATHS))
    assert {r.path for r in generated} == {p for p in PATHS if p != ("missing",)}


def test_physical_spans_round_trip():
    packed = packb(DOC)
    results = unpackb_projected(packed, PATHS)
    for result in results:
        start, end = result.span
        assert 0 <= start < end <= len(packed)
        assert unpackb(packed[start:end]) == result.value


def test_root_path_selects_whole_object():
    packed = packb(DOC)
    results = unpackb_projected(packed, ())
    assert len(results) == 1
    result = results[0]
    assert result.path == ()
    assert result.value == DOC
    assert result.span == (0, len(packed))


def test_spans_align_across_multiple_top_level_objects():
    packed = packb(DOC) + packb({"id": 11}) + packb([1, 2])
    unpacker = Unpacker()
    unpacker.feed(packed)

    first = unpacker.unpack_projected([("id",), ("items", 2)])
    assert unpacker.tell() == len(packb(DOC))
    assert _by_path(first)[("id",)].value == 7
    assert _by_path(first)[("items", 2)].value == DOC["items"][2]

    second = unpacker.unpack_projected([("id",)])
    assert second[0].value == 11
    third = unpacker.unpack_projected([(1,)])
    assert third[0].value == 2
    assert unpacker.tell() == len(packed)
    with pytest.raises(OutOfData):
        unpacker.unpack_projected([("id",)])


def test_recorded_offsets_match_full_reread():
    packed = packb(DOC)
    results = unpackb_projected(packed, PATHS)
    for result in results:
        # Re-open the object at the recorded physical offset with a full read.
        assert fb.unpackb(packed[result.start : result.end]) == result.value
    assert fb.unpackb(packed[0 : len(packed)]) == DOC


def test_duplicate_keys_modes():
    packed = (
        fb.Packer().pack_map_header(2)
        + packb("k")
        + packb(1)
        + packb("k")
        + packb(2)
    )

    all_results = unpackb_projected(packed, [("k",)], duplicate_keys=DUPLICATE_ALL)
    assert [r.value for r in all_results] == [1, 2]
    assert [r.occurrence for r in all_results] == [0, 1]
    assert all(unpackb(packed[r.start : r.end]) == r.value for r in all_results)
    assert all_results[0].end <= all_results[1].start

    first = unpackb_projected(packed, [("k",)], duplicate_keys=DUPLICATE_FIRST)
    assert [r.value for r in first] == [1]

    last = unpackb_projected(packed, [("k",)], duplicate_keys=DUPLICATE_LAST)
    assert [r.value for r in last] == [2]
    assert last[0].span == all_results[1].span
    assert last[0].occurrence == 0


def test_duplicate_last_matches_full_read_value():
    packed = (
        fb.Packer().pack_map_header(2)
        + packb("k")
        + packb({"n": 1})
        + packb("k")
        + packb({"n": 2})
    )
    full = unpackb(packed)
    result = unpackb_projected(packed, [("k",)], duplicate_keys=DUPLICATE_LAST)
    assert result[0].value == full["k"] == {"n": 2}


def test_duplicate_inside_fully_selected_ancestor():
    packed = (
        fb.Packer().pack_map_header(2)
        + packb("k")
        + packb(1)
        + packb("k")
        + packb(2)
    )
    # The ancestor map is rebuilt as a real dict, so last-wins matches a full read.
    result = unpackb_projected(packed, ())
    assert result[0].value == unpackb(packed) == {"k": 2}


def test_path_overlap_modes():
    packed = packb({"a": {"b": {"c": 1}}})
    selector = [("a",), ("a", "b"), ("a", "b", "c")]

    all_results = unpackb_projected(packed, selector, path_overlap=OVERLAP_ALL)
    assert [r.path for r in all_results] == [("a",), ("a", "b"), ("a", "b", "c")]

    ancestor = unpackb_projected(packed, selector, path_overlap=OVERLAP_ANCESTOR)
    assert [r.path for r in ancestor] == [("a",)]
    assert ancestor[0].value == {"b": {"c": 1}}

    descendant = unpackb_projected(packed, selector, path_overlap=OVERLAP_DESCENDANT)
    assert [r.path for r in descendant] == [("a", "b", "c")]
    assert descendant[0].value == 1


def test_path_overlap_with_primitive_descendant():
    packed = packb({"arr": [10, 20, 30]})
    selector = [("arr",), ("arr", 1)]

    ancestor = unpackb_projected(packed, selector, path_overlap=OVERLAP_ANCESTOR)
    assert [r.path for r in ancestor] == [("arr",)]

    descendant = unpackb_projected(packed, selector, path_overlap=OVERLAP_DESCENDANT)
    assert [r.path for r in descendant] == [("arr", 1)]
    assert descendant[0].value == 20


def test_overlap_and_duplicates_compose():
    packed = (
        fb.Packer().pack_map_header(1)
        + packb("a")
        + (
            fb.Packer().pack_map_header(2)
            + packb("c")
            + packb(1)
            + packb("c")
            + packb(2)
        )
    )
    selector = [("a",), ("a", "c")]
    result = unpackb_projected(
        packed, selector, path_overlap=OVERLAP_DESCENDANT, duplicate_keys=DUPLICATE_FIRST
    )
    assert [r.path for r in result] == [("a", "c")]
    assert result[0].value == 1


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 64])
def test_resume_after_every_cut_point(chunk_size):
    packed = packb(DOC)
    expected = [
        (r.path, r.value, r.start, r.end)
        for r in unpackb_projected(packed, PATHS)
    ]
    unpacker = Unpacker()
    result = None
    for pos in range(0, len(packed), chunk_size):
        unpacker.feed(packed[pos : pos + chunk_size])
        try:
            result = unpacker.unpack_projected(PATHS)
        except OutOfData:
            continue
        break
    assert result is not None
    assert [(r.path, r.value, r.start, r.end) for r in result] == expected
    assert unpacker.tell() == len(packed)


def test_incomplete_preview_is_never_returned():
    packed = packb(DOC)
    unpacker = Unpacker()
    for cut in range(1, len(packed)):
        unpacker = Unpacker()
        unpacker.feed(packed[:cut])
        with pytest.raises(OutOfData):
            unpacker.unpack_projected(PATHS)
        # Nothing was consumed beyond the buffered bytes; offsets stay stable.
        assert unpacker.tell() <= cut


def test_resume_from_completely_empty_buffer():
    packed = packb(DOC)
    expected = [
        (r.path, r.value, r.start, r.end)
        for r in unpackb_projected(packed, PATHS)
    ]
    unpacker = Unpacker()
    with pytest.raises(OutOfData):
        unpacker.unpack_projected(PATHS)
    unpacker.feed(packed[:10])
    with pytest.raises(OutOfData):
        unpacker.unpack_projected(PATHS)
    unpacker.feed(packed[10:])
    result = unpacker.unpack_projected(PATHS)
    assert [(r.path, r.value, r.start, r.end) for r in result] == expected
    assert unpacker.tell() == len(packed)


def test_cannot_change_projection_while_object_incomplete():
    packed = packb(DOC)
    unpacker = Unpacker()
    unpacker.feed(packed[:5])
    with pytest.raises(OutOfData):
        unpacker.unpack_projected(PATHS)
    with pytest.raises(ValueError):
        unpacker.unpack_projected([("id",)])
    with pytest.raises(ValueError):
        unpacker.unpack_projected(PATHS, duplicate_keys=DUPLICATE_FIRST)
    with pytest.raises(ValueError):
        unpacker.unpack_projected(PATHS, path_overlap=OVERLAP_ANCESTOR)
    # Same options still resume the pending object.
    unpacker.feed(packed[5:])
    result = unpacker.unpack_projected(PATHS)
    assert _by_path(result)[("id",)].value == 7


def test_resume_stays_aligned_with_next_object():
    first = packb({"sel": 42, "big": b"z" * 200})
    second = packb({"sel": 7})
    packed = first + second

    unpacker = Unpacker()
    cut = packed.index(b"\x2a")  # header of the selected integer 42
    unpacker.feed(packed[:cut])
    with pytest.raises(OutOfData):
        unpacker.unpack_projected([("sel",)])
    unpacker.feed(packed[cut:])

    one = unpacker.unpack_projected([("sel",)])
    assert [r.value for r in one] == [42]
    assert unpacker.tell() == len(first)
    two = unpacker.unpack_projected([("sel",)])
    assert [r.value for r in two] == [7]
    assert unpacker.tell() == len(packed)


def test_file_like_streaming_with_tiny_read_size():
    packed = packb(DOC) + packb(DOC)
    unpacker = Unpacker(BytesIO(packed), read_size=1)
    first = unpacker.unpack_projected(PATHS)
    second = unpacker.unpack_projected(PATHS)
    assert [r.value for r in first] == [r.value for r in second]
    assert unpacker.tell() == len(packed)


def test_unselected_values_are_not_constructed():
    calls = {"object": 0, "list": 0, "ext": 0}

    def object_hook(obj):
        calls["object"] += 1
        return obj

    def list_hook(obj):
        calls["list"] += 1
        return obj

    def ext_hook(code, data):
        calls["ext"] += 1
        return ("ext", code, data)

    doc = {
        "items": [ExtType(7, b"x") for _ in range(500)],
        "nested": [{"skip_me": i} for i in range(500)],
        "pick": {"target": [1, 2, 3]},
    }
    packed = packb(doc)
    unpacker = Unpacker(
        object_hook=object_hook, list_hook=list_hook, ext_hook=ext_hook
    )
    unpacker.feed(packed)
    results = unpacker.unpack_projected([("pick", "target")])

    assert results[0].value == [1, 2, 3]
    # Only the selected target array is built; the unselected ext items and
    # nested dicts are skipped without any hook invocation.
    assert calls == {"object": 0, "list": 1, "ext": 0}


def test_selected_ext_uses_ext_hook():
    doc = {"a": ExtType(9, b"abc"), "b": ExtType(8, b"def")}
    packed = packb(doc)
    result = unpackb_projected(
        packed, [("a",)], ext_hook=lambda code, data: (code, data)
    )
    assert result[0].value == (9, b"abc")


def test_selected_values_share_full_read_semantics():
    doc = {"raw": "s", "bin": b"b", "ts": fb.Timestamp(42, 0), "arr": [1, 2]}
    packed = packb(doc)

    def object_hook(obj):
        obj["hooked"] = True
        return obj

    kwargs = dict(
        raw=False,
        use_list=False,
        timestamp=2,
        object_hook=object_hook,
    )
    full = unpackb(packed, **kwargs)
    result = unpackb_projected(packed, [("raw",), ("bin",), ("ts",), ("arr",)], **kwargs)
    found = _by_path(result)
    assert found[("raw",)].value == full["raw"]
    assert found[("bin",)].value == full["bin"]
    assert found[("ts",)].value == full["ts"]
    assert found[("arr",)].value == full["arr"]
    assert isinstance(found[("arr",)].value, tuple)


def test_object_pairs_hook_on_selected_map():
    doc = {"a": 1, "b": 2}
    packed = packb(doc)
    result = unpackb_projected(
        packed, (), object_pairs_hook=lambda pairs: sum(v for _, v in pairs)
    )
    assert result[0].value == 3


def test_constructor_options_are_reused():
    unpacker = Unpacker(projection=[("id",)], duplicate_keys=DUPLICATE_LAST)
    unpacker.feed(packb(DOC))
    assert unpacker.unpack_projected()[0].value == 7


def test_per_call_options_override_constructor():
    packed = (
        fb.Packer().pack_map_header(2)
        + packb("k")
        + packb(1)
        + packb("k")
        + packb(2)
    )
    unpacker = Unpacker(duplicate_keys=DUPLICATE_FIRST)
    unpacker.feed(packed)
    result = unpacker.unpack_projected([("k",)], duplicate_keys=DUPLICATE_LAST)
    assert result[0].value == 2


def test_missing_projection_raises():
    unpacker = Unpacker()
    unpacker.feed(packb(DOC))
    with pytest.raises(ValueError):
        unpacker.unpack_projected()


@pytest.mark.parametrize(
    "projection",
    [
        "not-a-tuple",
        [["id"]],
        [("ok", 1.5)],
        [(None,)],
        [(True,)],
        [("ok", -1)],
    ],
)
def test_invalid_projection_paths(projection):
    with pytest.raises((TypeError, ValueError)):
        unpackb_projected(packb(DOC), projection)


def test_empty_selector_skips_everything_and_returns_nothing():
    packed = packb(DOC)
    assert unpackb_projected(packed, []) == []
    unpacker = Unpacker()
    unpacker.feed(packed + packb("after"))
    assert unpacker.unpack_projected([]) == []
    assert unpacker.tell() == len(packed)
    assert unpacker.unpack() == "after"


def test_path_type_mismatch_does_not_raise_or_deseync():
    packed = packb([1, 2, 3]) + packb({"0": "map"})
    unpacker = Unpacker()
    unpacker.feed(packed)
    # A map-key path against an array, and an index path against a map.
    assert unpacker.unpack_projected([("0",)]) == []
    assert unpacker.unpack_projected([(0,)]) == []
    assert unpacker.tell() == len(packed)


def test_invalid_mode_strings():
    with pytest.raises(ValueError):
        Unpacker(duplicate_keys="nope")
    with pytest.raises(ValueError):
        Unpacker(path_overlap="nope")


def test_incomplete_oneshot_raises_value_error():
    packed = packb(DOC)
    with pytest.raises(ValueError, match="incomplete input"):
        unpackb_projected(packed[:-1], PATHS)


def test_trailing_bytes_raise_extra_data():
    packed = packb(DOC) + b"\x01"
    with pytest.raises(fb.ExtraData) as exc_info:
        unpackb_projected(packed, PATHS)
    assert bytes(exc_info.value.extra) == b"\x01"


def test_normal_full_read_path_is_unchanged():
    packed = packb(DOC)
    unpacker = Unpacker()
    unpacker.feed(packed)
    assert unpacker.unpack() == DOC
    assert unpacker.tell() == len(packed)

    unpacker = Unpacker()
    unpacker.feed(packb(1) + packb("abc"))
    unpacker.skip()
    assert unpacker.unpack() == "abc"


def test_chunked_selected_slice_across_unselected_ext_array():
    doc = {
        "items": [ExtType(3, b"payload-%04d" % i) for i in range(2000)],
        "pick": {"deep": ["a", "b", "c"]},
    }
    packed = packb(doc)
    expected = unpackb_projected(packed, [("pick", "deep", 2)])[0].value

    unpacker = Unpacker(ext_hook=lambda code, data: pytest.fail("ext_hook called"))
    for pos in range(0, len(packed), 4):
        unpacker.feed(packed[pos : pos + 4])
        try:
            result = unpacker.unpack_projected([("pick", "deep", 2)])
        except OutOfData:
            continue
        break
    assert result[0].value == expected == "c"
    assert unpacker.tell() == len(packed)


@pytest.mark.thread_unsafe(reason="tracemalloc changes process-wide state")
def test_peak_memory_stays_bounded_for_unselected_large_bin():
    blob_size = 33 * 1024 * 1024
    packed = packb({"blob": b"x" * blob_size, "pick": 1})

    already_tracing = tracemalloc.is_tracing()
    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        result = unpackb_projected(packed, [("pick",)])
        peak = tracemalloc.get_traced_memory()[1] - baseline
    finally:
        if not already_tracing:
            tracemalloc.stop()

    assert result[0].value == 1
    # The unavoidable internal stream buffer is ~len(packed); the projection
    # must not add another payload-sized copy on top of it.
    assert peak < len(packed) + 32 * 1024 * 1024


@pytest.mark.thread_unsafe(reason="tracemalloc changes process-wide state")
@pytest.mark.parametrize("chunk_size", [1024, 4096, 64 * 1024])
def test_streaming_peak_memory_under_32mib_for_huge_unselected_payload(
    chunk_size,
):
    blob_size = 33 * 1024 * 1024
    packed = packb({"blob": b"y" * blob_size, "pick": 1})

    unpacker = Unpacker()
    already_tracing = tracemalloc.is_tracing()
    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    result = None
    for pos in range(0, len(packed), chunk_size):
        unpacker.feed(packed[pos : pos + chunk_size])
        try:
            result = unpacker.unpack_projected([("pick",)])
        except OutOfData:
            continue
    peak = tracemalloc.get_traced_memory()[1] - baseline
    if not already_tracing:
        tracemalloc.stop()

    assert result[0].value == 1
    # The 33 MiB unselected blob flows through in small chunks without ever
    # being buffered or copied as a whole.
    assert peak < 32 * 1024 * 1024
    assert unpacker.tell() == len(packed)


def test_integer_and_bytes_map_keys():
    doc = {1: "one", b"k": "two"}
    packed = packb(doc)
    result = unpackb_projected(
        packed, [(1,), (b"k",)], strict_map_key=False
    )
    found = _by_path(result)
    assert found[(1,)].value == "one"
    assert found[(b"k",)].value == "two"
