import hashlib
import struct
import tempfile
import timeit

import pytest

from msgpack.ext import ExtType, UnknownExt
from msgpack.fallback import Packer, Unpacker
from msgpack.migration import ExtDictionary, Migrator


def pack_ext(code, payload, header="ext8"):
    """Encode an ext object, choosing the outer length representation."""
    if header == "fixext4":
        assert len(payload) == 4
        return b"\xd6" + struct.pack("b", code) + payload
    if header == "ext8":
        return b"\xc7" + struct.pack("Bb", len(payload), code) + payload
    if header == "ext16":
        return b"\xc8" + struct.pack(">Hb", len(payload), code) + payload
    if header == "ext32":
        return b"\xc9" + struct.pack(">Ib", len(payload), code) + payload
    raise ValueError(header)


def test_unknown_ext_keeps_original_length_header():
    # A 4-byte payload sent as ext8: a plain unpack/repack cycle rewrites
    # it as fixext4, so the old endpoint no longer sees its own bytes.
    wire = pack_ext(42, b"data", header="ext8")
    plain = Unpacker()
    plain.feed(wire)
    assert Packer().pack(plain.unpack()) != wire

    migrator = Migrator()
    assert migrator.migrate(wire, "relay") == wire


@pytest.mark.parametrize("header", ["fixext4", "ext8", "ext16", "ext32"])
def test_unknown_ext_roundtrip_byte_identical(header):
    payload = b"\xde\xad\xbe\xef" if header == "fixext4" else bytes(range(64))
    wire = pack_ext(7, payload, header=header)
    migrator = Migrator()
    assert migrator.migrate(wire, "relay") == wire


def test_provenance_available_from_product():
    wire = pack_ext(9, b"payload", header="ext16")
    migrator = Migrator()
    obj = migrator.unpackb(wire, "batch-1")
    assert isinstance(obj, UnknownExt)
    assert obj.code == 9
    assert obj.data == b"payload"
    assert obj.raw == wire  # original encoding, header included
    assert obj.source == "batch-1"  # source batch
    assert obj.unknown is True  # evidence of missing definition


def test_known_fields_follow_approved_rules():
    migrator = Migrator()
    migrator.register_dictionary("st", {1: lambda code, data: ("decoded", data)})
    known_wire = pack_ext(1, b"k", header="ext8")
    unknown_wire = pack_ext(2, b"u", header="ext16")
    out = migrator.migrate(known_wire + unknown_wire, "st")
    # Known ext is decoded and re-encoded under the approved rules...
    assert out.startswith(Packer().pack(("decoded", b"k")))
    # ...while the unknown ext keeps its original encoding.
    assert out.endswith(unknown_wire)


def test_ext_header_split_across_chunks():
    wire = pack_ext(5, b"x" * 300, header="ext16")
    migrator = Migrator()
    unpacker = migrator.unpacker("split")
    results = []
    for i in range(len(wire)):  # feed one byte at a time
        unpacker.feed(wire[i : i + 1])
        results.extend(unpacker)
    assert len(results) == 1
    assert results[0].raw == wire
    assert results[0].data == b"x" * 300


def test_file_like_reader_with_tiny_reads():
    # Small reads force buffer compaction while an ext object is incomplete.
    import io

    from msgpack.ext import Timestamp

    first = pack_ext(7, b"a" * 100, header="ext16")
    second = pack_ext(8, b"b" * 50, header="ext8")
    wire = first + second + Packer().pack(Timestamp(42, 999)) + Packer().pack({"k": 1})
    migrator = Migrator()
    unpacker = migrator.unpacker("file", io.BytesIO(wire), read_size=16)
    objs = list(unpacker)
    assert objs[0].raw == first
    assert objs[1].raw == second
    assert objs[2] == Timestamp(42, 999)  # timestamps bypass the raw hook
    assert objs[3] == {"k": 1}
    assert migrator.migrate(wire, "file") == wire


def test_nested_and_adjacent_extents():
    migrator = Migrator()
    migrator.register_dictionary("mix", {1: lambda code, data: "old-gen"})
    old_gen = pack_ext(1, b"o", header="ext8")
    new_gen = pack_ext(2, b"n" * 40, header="ext16")
    inner = pack_ext(3, b"deep", header="ext8")
    packer = Packer()
    # Two generations adjacent at top level, plus one hidden in a nested map.
    # Build the nested container manually so the raw ext bytes are embedded.
    nested = b"\x81" + packer.pack("outer") + b"\x91" + b"\x81" + packer.pack("inner") + inner
    stream = old_gen + new_gen + nested

    unpacker = migrator.unpacker("mix")
    unpacker.feed(stream)
    first, second, third = list(unpacker)

    assert first == "old-gen"  # known old generation decoded
    assert isinstance(second, UnknownExt) and second.raw == new_gen
    captured = third["outer"][0]["inner"]
    assert isinstance(captured, UnknownExt) and captured.raw == inner
    assert captured.data == b"deep"

    # Migrating the captured objects reproduces the original stream exactly.
    out = Packer().pack(first) + Packer().pack(second) + Packer().pack(third)
    assert out == Packer().pack("old-gen") + new_gen + nested


def test_each_source_resolves_against_its_own_dictionary():
    migrator = Migrator()
    # Both stations use code 7 with different meanings.
    migrator.register_dictionary("alpha", {7: lambda code, data: ("alpha", data)})
    wire = pack_ext(7, b"same-code", header="ext8")

    alpha_obj = migrator.unpackb(wire, "alpha")
    beta_obj = migrator.unpackb(wire, "beta")  # beta's dictionary not open yet
    assert alpha_obj == ("alpha", b"same-code")
    assert isinstance(beta_obj, UnknownExt)

    # Late reopen: beta's dictionary arrives; each item only trusts its own.
    migrator.register_dictionary("beta", {7: lambda code, data: ("beta", data)})
    product = migrator.resolve({"a": alpha_obj, "b": beta_obj})
    assert product == {"a": ("alpha", b"same-code"), "b": ("beta", b"same-code")}


def test_reopened_dictionary_replaces_previous():
    migrator = Migrator()
    migrator.register_dictionary("st", {3: lambda code, data: "v1"})
    wire = pack_ext(3, b"x", header="ext8")
    assert migrator.unpackb(wire, "st") == "v1"

    migrator.register_dictionary("st", {4: lambda code, data: "v2"})
    obj = migrator.unpackb(wire, "st")  # code 3 no longer known
    assert isinstance(obj, UnknownExt)
    migrator.register_dictionary("st", {3: lambda code, data: "v3"})
    assert migrator.resolve(obj) == "v3"


def test_unknown_ext_without_raw_packs_canonically():
    assert Packer().pack(UnknownExt(4, b"abcd")) == pack_ext(4, b"abcd", "fixext4")


def test_unknown_ext_validation():
    with pytest.raises(TypeError):
        UnknownExt("1", b"data")
    with pytest.raises(ValueError):
        UnknownExt(128, b"data")
    with pytest.raises(TypeError):
        UnknownExt(1, "not-bytes")
    with pytest.raises(TypeError):
        UnknownExt(1, b"data", raw="not-bytes")


def test_ext_dictionary_api():
    dictionary = ExtDictionary({1: lambda code, data: "one"})
    assert 1 in dictionary and len(dictionary) == 1

    @dictionary.register(2)
    def decode_two(code, data):
        return "two"

    assert dictionary.decode(2, b"") == "two"
    dictionary.update({3: lambda code, data: "three"})
    assert len(dictionary) == 3
    with pytest.raises(ValueError):
        dictionary.register(200, decode_two)
    with pytest.raises(TypeError):
        dictionary.register(4, "not-callable")


def test_migrator_rejects_user_ext_hooks():
    with pytest.raises(TypeError):
        Migrator(ext_hook=ExtType)
    with pytest.raises(TypeError):
        Migrator(raw_ext_hook=lambda c, d, r: None)


def test_migration_memory_bounded_with_interleaved_large_exts():
    # Several large unknown exts interleaved with small items, migrated
    # through a stream: extra memory must stay under 32 MiB.
    big_payloads = [bytes([i]) * (4 * 1024 * 1024) for i in range(4)]
    packer = Packer()
    parts = []
    for i, payload in enumerate(big_payloads):
        parts.append(packer.pack({"seq": i, "kind": "small"}))
        parts.append(pack_ext(90 + i, payload, header="ext32"))
        parts.append(packer.pack([i, "filler", True]))
    stream = b"".join(parts)
    expected = hashlib.sha256(stream).hexdigest()

    chunk_size = 256 * 1024
    chunks = [stream[i : i + chunk_size] for i in range(0, len(stream), chunk_size)]

    import tracemalloc

    migrator = Migrator()
    with tempfile.TemporaryFile() as out:
        tracemalloc.start()
        try:
            count = migrator.migrate_stream("bulk", chunks, out)
        finally:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        assert peak <= 32 * 1024 * 1024
        assert count == 12
        out.seek(0)
        assert hashlib.sha256(out.read()).hexdigest() == expected


def test_normal_item_throughput_not_below_80_percent():
    packer = Packer()
    item = {"key": 12345, "vals": [1, 2, 3, "x" * 16], "flag": True, "num": 3.5}
    blob = packer.pack(item) * 20000

    migrator = Migrator()

    def run_plain():
        unpacker = Unpacker()
        unpacker.feed(blob)
        return sum(1 for _ in unpacker)

    def run_migrator():
        unpacker = migrator.unpacker("bench")
        unpacker.feed(blob)
        return sum(1 for _ in unpacker)

    assert run_plain() == run_migrator() == 20000
    t_plain = min(timeit.repeat(run_plain, number=5, repeat=5))
    t_migrator = min(timeit.repeat(run_migrator, number=5, repeat=5))
    assert t_migrator <= t_plain / 0.8
