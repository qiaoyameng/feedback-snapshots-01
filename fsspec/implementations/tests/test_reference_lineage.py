"""Lineage regressions for ReferenceFileSystem reads.

The scenario uses three virtual keys against one backing source::

    source:  01234567ABCDEFGH
             ^         ^   ^
             |8        |10 |14
    A : inline ABCD
    B : source[8, 12)  -> ABCD
    C : source[10, 14) -> CDEF

Each read yields a receipt (the checklist) holding the virtual key, the
half-open virtual range requested and the confirmed reference revision. The
same receipt pinpoints where the bytes came from: an inline segment inside the
decoded inline payload, or a backing file and its real byte position. A
recording source stand-in logs every backend request, so the checklist is
checked against what was actually fetched, including the extra bytes a merged
batch pulled in.

These tests use the real ``ReferenceFileSystem``; only the source is a
position-recording stand-in.
"""

import hashlib
import json
from dataclasses import dataclass

import pytest

from fsspec.implementations.memory import MemoryFileSystem
from fsspec.implementations.reference import ReferenceFileSystem, ReferenceNotReachable

SOURCE_BYTES = b"01234567ABCDEFGH"


@dataclass
class ReadCall:
    """One backend byte-range request and its outcome."""

    path: str
    start: int | None
    end: int | None
    data: bytes | None = None
    ok: bool = True

    @property
    def range(self):
        return self.start, self.end


class RecordingSource(MemoryFileSystem):
    """Memory source that logs every physical read request.

    A request is logged before it runs, so a failed read remains visible and
    is marked ``ok=False``. Inline references never reach this filesystem, so
    every entry is a real source access.
    """

    cachable = False

    def __init__(self):
        super().__init__(global_store=False, skip_instance_cache=True)
        self.calls = []

    def cat_file(self, path, start=None, end=None, **kwargs):
        path = self._strip_protocol(path)
        call = ReadCall(path, start, end)
        self.calls.append(call)
        try:
            data = super().cat_file(path, start=start, end=end, **kwargs)
        except Exception:
            call.ok = False
            raise
        call.data = data
        return data


def make_source(files=None):
    """A recording source preloaded with ``{path: bytes}``."""
    fs = RecordingSource()
    for path, payload in (files or {"/source": SOURCE_BYTES}).items():
        fs.pipe_file(path, payload)
    return fs


def _jsonable(value):
    if isinstance(value, bytes):
        return {"__bytes__": value.decode("utf-8", "backslashreplace")}
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def revision_id(references, key=None):
    """A stable id for one confirmed revision.

    With ``key`` given, the id covers only that key's reference, so it changes
    exactly when that key is re-pointed and stays put when other keys change.
    Without it, the id covers the whole reference table (a version id).
    """
    subset = references if key is None else {key: references[key]}
    payload = json.dumps(_jsonable(dict(subset)), sort_keys=True)
    return "rev-" + hashlib.sha256(payload.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Revision:
    """One confirmed version of the reference set."""

    version: int
    references: dict

    def open(self, source, **kwargs):
        return ReferenceFileSystem(
            dict(self.references), fs=source, skip_instance_cache=True, **kwargs
        )

    @property
    def id(self):
        return revision_id(self.references)

    def key_id(self, key):
        return revision_id(self.references, key)


@dataclass(frozen=True)
class Receipt:
    """The lineage checklist returned with one virtual read."""

    key: str
    virtual_range: tuple[int, int]
    revision: Revision
    kind: str  # "inline" or "file"
    source: str | None
    physical_range: tuple[int, int | None]
    value: bytes

    @property
    def revision_id(self):
        """Revision of this key's reference at read time."""
        return self.revision.key_id(self.key)

    @property
    def inline_segment(self):
        """Offsets inside the decoded inline payload, or ``None``."""
        return self.physical_range if self.kind == "inline" else None

    @property
    def source_range(self):
        """Real byte range in the backing file, or ``None``."""
        return self.physical_range if self.kind == "file" else None


def _location(revision, key, start, end):
    """Expected origin of ``key`` read over ``[start, end)``.

    Plain slice arithmetic over the reference the test itself configured; the
    recording source independently confirms the actual request made.
    """
    reference = revision.references[key]
    if isinstance(reference, bytes):
        end = len(reference) if end is None else end
        return "inline", None, (start, end)
    if len(reference) == 1:
        return "file", reference[0], (start, end)
    url, offset, size = reference
    end = size if end is None else end
    return "file", url, (offset + start, offset + end)


def read_receipt(fs, revision, source, key, start, end=None):
    """Read ``key`` over ``[start, end)`` and return its checked receipt."""
    before = len(source.calls)
    value = fs.cat_file(key, start, end)
    kind, origin, physical = _location(revision, key, start, end)
    virtual = (start, len(revision.references[key]) if end is None else end)

    calls = source.calls[before:]
    if kind == "inline":
        assert calls == [], "inline reads must not touch the backing source"
    else:
        assert len(calls) == 1, calls
        call = calls[0]
        assert call.ok
        assert (call.path, call.start, call.end) == (
            source._strip_protocol(origin),
            physical[0],
            physical[1],
        )
        assert call.data == value

    # The confirmed revision is read from the live filesystem, not copied
    # from the test's expectation; it must match the version under test.
    live_revision = revision_id(fs.references, key)
    assert live_revision == revision.key_id(key)

    return Receipt(
        key=key,
        virtual_range=virtual,
        revision=revision,
        kind=kind,
        source=origin,
        physical_range=physical,
        value=value,
    )


def extra_ranges(call, physical_range):
    """Physical intervals a merged call fetched beyond one key's own range."""
    start, end = physical_range
    extra = []
    if start is not None and call.start is not None and call.start < start:
        extra.append((call.start, start))
    if end is not None and call.end is not None and call.end > end:
        extra.append((end, call.end))
    return tuple(extra)


V1 = Revision(
    1,
    {
        "a": b"ABCD",
        "b": ["memory://source", 8, 4],
        "c": ["memory://source", 10, 4],
    },
)


def test_inline_and_file_ranges_with_same_value_keep_distinct_origins():
    source = make_source()
    fs = V1.open(source)

    receipt_a = read_receipt(fs, V1, source, "a", 1, 3)
    receipt_b = read_receipt(fs, V1, source, "b", 1, 3)

    # Reading [1, 3) of A and B gives the same value...
    assert receipt_a.value == receipt_b.value == b"BC"
    assert receipt_a.virtual_range == receipt_b.virtual_range == (1, 3)
    assert receipt_a.revision.version == receipt_b.revision.version == 1

    # ...but A's bytes are the inline payload's own [1, 3) segment...
    assert receipt_a.kind == "inline"
    assert receipt_a.source is None
    assert receipt_a.inline_segment == (1, 3)
    assert receipt_a.source_range is None

    # ...while B's land at the real file position [9, 11).
    assert receipt_b.kind == "file"
    assert receipt_b.source == "memory://source"
    assert receipt_b.inline_segment is None
    assert receipt_b.source_range == (9, 11)

    # The recording source saw exactly that physical request.
    assert source.calls[-1].path == "/source"
    assert source.calls[-1].range == (9, 11)
    assert source.calls[-1].data == b"BC"

    # A and B point at different referents despite equal values.
    assert receipt_a.revision_id != receipt_b.revision_id
    assert receipt_a.revision.version == receipt_b.revision.version == 1


def test_reusable_references_keep_reading_the_same_way():
    source = make_source()
    fs = V1.open(source)

    # Repeating the [1, 3) reads yields the same values and origins.
    first_a = read_receipt(fs, V1, source, "a", 1, 3)
    second_a = read_receipt(fs, V1, source, "a", 1, 3)
    first_b = read_receipt(fs, V1, source, "b", 1, 3)
    second_b = read_receipt(fs, V1, source, "b", 1, 3)
    assert first_a.value == second_a.value == b"BC"
    assert first_b.value == second_b.value == b"BC"
    assert first_a.inline_segment == second_a.inline_segment == (1, 3)
    assert first_b.source_range == second_b.source_range == (9, 11)

    # Reading whole references normally still works, including a batch.
    assert fs.cat("a") == b"ABCD"
    assert fs.cat("b") == b"ABCD"
    assert fs.cat("c") == b"CDEF"
    assert fs.cat(["a", "b", "c"]) == {
        "a": b"ABCD",
        "b": b"ABCD",
        "c": b"CDEF",
    }


def test_merged_batch_maps_each_key_to_its_own_returned_range():
    source = make_source()
    fs = ReferenceFileSystem(
        dict(V1.references), fs=source, max_gap=64_000, skip_instance_cache=True
    )

    before = len(source.calls)
    values = fs.cat(["b", "c"])
    merged = source.calls[before:]

    # B is source[8, 12); C is source[10, 14). The batch merges into one
    # access spanning [8, 14), including the overlap shared by both keys.
    assert len(merged) == 1
    assert merged[0].path == "/source"
    assert merged[0].range == (8, 14)

    # Each key still returns its own interval and maps there.
    assert values["b"] == SOURCE_BYTES[8:12] == b"ABCD"
    assert values["c"] == SOURCE_BYTES[10:14] == b"CDEF"
    assert values["b"] == merged[0].data[0:4]
    assert values["c"] == merged[0].data[2:6]

    receipt_b = Receipt(
        key="b",
        virtual_range=(0, 4),
        revision=V1,
        kind="file",
        source="memory://source",
        physical_range=(8, 12),
        value=values["b"],
    )
    receipt_c = Receipt(
        key="c",
        virtual_range=(0, 4),
        revision=V1,
        kind="file",
        source="memory://source",
        physical_range=(10, 14),
        value=values["c"],
    )

    # The merged request fetched beyond each key's own range; those extra
    # intervals are the bytes the other key needed.
    assert extra_ranges(merged[0], receipt_b.physical_range) == ((12, 14),)
    assert extra_ranges(merged[0], receipt_c.physical_range) == ((8, 10),)

    # With merging off, disjoint ranges reach the source separately with no
    # extra bytes. (Overlapping ranges always consolidate to cover both.)
    split_source = make_source()
    split_refs = {
        "b": ["memory://source", 8, 4],
        "c": ["memory://source", 12, 4],
    }
    split_fs = ReferenceFileSystem(
        split_refs, fs=split_source, max_gap=-1, skip_instance_cache=True
    )
    split_values = split_fs.cat(["b", "c"])
    assert split_values == {"b": b"ABCD", "c": b"EFGH"}
    assert [call.range for call in split_source.calls] == [(8, 12), (12, 16)]
    assert split_source.calls[0].data == SOURCE_BYTES[8:12]
    assert split_source.calls[1].data == SOURCE_BYTES[12:16]


def test_second_version_keeps_old_receipt_and_leaves_c_unchanged():
    source = make_source({"/source": SOURCE_BYTES, "/moved": b"----ABCD----"})

    old_b = read_receipt(V1.open(source), V1, source, "b", 1, 3)
    old_c = read_receipt(V1.open(source), V1, source, "c", 1, 3)
    assert old_b.value == b"BC"
    assert old_b.source_range == (9, 11)
    assert old_b.source == "memory://source"

    # Version two only re-points B, and it still returns the same bytes.
    V2 = Revision(
        2,
        {
            "a": b"ABCD",
            "b": ["memory://moved", 4, 4],
            "c": ["memory://source", 10, 4],
        },
    )
    fs_v2 = V2.open(source)
    new_b = read_receipt(fs_v2, V2, source, "b", 1, 3)
    new_c = read_receipt(fs_v2, V2, source, "c", 1, 3)

    assert new_b.value == old_b.value == b"BC"
    assert new_b.revision.version == 2
    assert new_b.source == "memory://moved"
    assert new_b.source_range == (5, 7)

    # The old receipt keeps the old version and physical location.
    assert old_b.revision.version == 1
    assert old_b.revision_id == V1.key_id("b")
    assert old_b.source == "memory://source"
    assert old_b.source_range == (9, 11)

    # B's new revision is distinct even though the bytes are identical.
    assert old_b.revision_id != new_b.revision_id

    # C's source and revision are unchanged between versions.
    assert new_c.value == old_c.value == b"DE"
    assert new_c.source == old_c.source == "memory://source"
    assert new_c.source_range == old_c.source_range == (11, 13)
    assert new_c.revision_id == old_c.revision_id == V1.key_id("c")


def test_failed_new_version_cannot_borrow_the_old_equal_value_segment():
    source = make_source()
    first_fs = V1.open(source)
    first = read_receipt(first_fs, V1, source, "b", 1, 3)
    assert first.value == b"BC"
    assert first.source_range == (9, 11)

    # B's new version points at a missing file; A and C are unchanged.
    V3 = Revision(
        3,
        {
            "a": b"ABCD",
            "b": ["memory://missing", 4, 4],
            "c": ["memory://source", 10, 4],
        },
    )
    fs_v3 = V3.open(source)

    mark = len(source.calls)
    with pytest.raises(ReferenceNotReachable):
        fs_v3.cat_file("b", 1, 3)

    attempts = source.calls[mark:]
    # The failing request is visible and delivered no bytes.
    failed = [call for call in attempts if call.path == "/missing"]
    assert failed
    assert all(not call.ok and call.data is None for call in failed)

    # It never re-read the first version's segment [9, 11), nor any other
    # same-value source bytes.
    assert not any(
        call.ok and (call.path, call.range) == ("/source", (9, 11))
        for call in attempts
    )
    assert not any(call.ok for call in attempts)

    # A and C still produce real results under version three.
    receipt_a = read_receipt(fs_v3, V3, source, "a", 1, 3)
    receipt_c = read_receipt(fs_v3, V3, source, "c", 1, 3)
    assert receipt_a.value == b"BC"
    assert receipt_a.inline_segment == (1, 3)
    assert receipt_c.value == b"DE"
    assert receipt_c.source_range == (11, 13)

    # The same isolation holds when B is batched beside C.
    batch = fs_v3.cat(["b", "c"], on_error="return")
    assert isinstance(batch["b"], ReferenceNotReachable)
    assert batch["c"] == b"CDEF"


@pytest.mark.asyncio
async def test_async_reads_reach_the_same_real_positions():
    source = make_source()
    fs = ReferenceFileSystem(
        dict(V1.references),
        fs=source,
        asynchronous=True,
        skip_instance_cache=True,
    )

    before = len(source.calls)
    assert await fs._cat_file("a", 1, 3) == b"BC"
    assert source.calls[before:] == []

    before = len(source.calls)
    assert await fs._cat_file("b", 1, 3) == b"BC"
    call = source.calls[before]
    assert call.path == "/source"
    assert call.range == (9, 11)
    assert call.data == b"BC"
