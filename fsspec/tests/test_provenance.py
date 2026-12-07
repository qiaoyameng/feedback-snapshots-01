import threading

import pytest

from fsspec import Mount, plan_reads, read_plan
from fsspec.implementations.local import LocalFileSystem
from fsspec.implementations.memory import MemoryFileSystem
from fsspec.provenance import cache_plan, verify_receipt


@pytest.fixture
def dirs(tmp_path):
    real = tmp_path / "long-name-real"
    real.mkdir()
    (real / "sales.csv").write_bytes(b"v1-local")
    alias = tmp_path / "alias-dir"
    alias.symlink_to(real)
    other = tmp_path / "other"
    other.mkdir()
    (other / "sales.csv").write_bytes(b"v2-other")
    return real, alias, other


@pytest.fixture
def fses():
    local = LocalFileSystem(skip_instance_cache=True)
    memory = MemoryFileSystem(skip_instance_cache=True, global_store=False)
    return local, memory


def mounts(local, memory, real, alias):
    return [
        Mount("long", local, str(real)),
        Mount("alias", local, str(alias)),
        Mount("memory", memory, ""),
    ]


def test_same_local_object_shares_one_read_and_memory_is_separate(
    dirs, fses, monkeypatch
):
    real, alias, _ = dirs
    local, memory = fses
    memory.pipe_file("/sales.csv", b"v1-memory")
    plan = plan_reads(mounts(local, memory, real, alias))

    # The two local mounts are the same object, the memory file is not.
    assert plan.fact("long").object.same_object(plan.fact("alias").object)
    assert not plan.fact("long").object.same_object(plan.fact("memory").object)
    receipt = plan.receipt()
    assert receipt["read_count"] == 2
    assert sorted(receipt["reads"].values()) == [["long", "alias"], ["memory"]]
    assert all(f["mount"] in {"long", "alias", "memory"} for f in receipt["mounts"])
    assert len(receipt["mounts"]) == 3
    # Both real reads happen; only the local one is an observable open.
    assert receipt["observable_read_count"] == 1
    assert receipt["direct_read_count"] == 1

    opens = []
    original = local.open

    def counting_open(path, mode="rb", **kwargs):
        if mode == "rb":
            opens.append(path)
        return original(path, mode, **kwargs)

    monkeypatch.setattr(local, "open", counting_open)
    events = []
    result = read_plan(plan, mounts(local, memory, real, alias), observer=events.append)
    assert result["long"] == result["alias"] == b"v1-local"
    assert result["memory"] == b"v1-memory"
    assert len(events) == plan.receipt()["read_count"]
    assert [e.observable for e in events if e.object.backend == "local"] == [True]
    assert len(opens) == 1
    assert verify_receipt(plan, len(opens))
    assert verify_receipt(plan, {"local": 1})


def test_unrelated_local_roots_are_not_merged_by_basename(dirs, fses):
    real, _, other = dirs
    local, _ = fses
    plan = plan_reads(
        [Mount("left", local, str(real)), Mount("right", local, str(other))]
    )
    assert not plan.fact("left").object.same_object(plan.fact("right").object)
    assert plan.receipt()["read_count"] == 2


def test_insufficient_identity_proof_keeps_mounts_separate():
    memory = MemoryFileSystem(skip_instance_cache=True)
    other_memory = MemoryFileSystem(skip_instance_cache=True, global_store=False)
    memory.pipe_file("/sales.csv", b"same-bytes")
    other_memory.pipe_file("/sales.csv", b"same-bytes")
    plan = plan_reads(
        [
            Mount("one", memory, ""),
            Mount("two", other_memory, ""),
        ]
    )
    assert not plan.fact("one").object.same_object(plan.fact("two").object)
    assert plan.receipt()["read_count"] == 2
    assert (
        read_plan(plan, [Mount("one", memory, ""), Mount("two", other_memory, "")])[
            "one"
        ]
        == b"same-bytes"
    )


def test_same_memory_path_is_one_object_across_mounts():
    memory = MemoryFileSystem(skip_instance_cache=True, global_store=False)

    memory.pipe_file("/nested/sales.csv", b"bytes")
    plan = plan_reads(
        [
            Mount("a", memory, ""),
            Mount("b", memory, "/nested"),
        ],
        relative="sales.csv",
    )
    # "a" resolves sales.csv at the root (nothing there); "b" below /nested.
    assert [f.mount for f in plan.facts] == ["b"]
    assert plan.receipt()["read_count"] == 1


def test_two_rounds_with_slow_old_read(dirs, fses, monkeypatch):
    real, alias, other = dirs
    local, memory = fses
    memory.pipe_file("/sales.csv", b"v1-memory")
    roots = mounts(local, memory, real, alias)
    old_plan = plan_reads(roots)
    cache = {}
    cache_plan(old_plan, cache)

    # Round two: the alias now points at different contents and the memory
    # entry was republished at the same path; the long root is unchanged.
    alias.unlink()
    alias.symlink_to(other)
    memory.pipe_file("/sales.csv", b"v2-memory")
    new_plan = plan_reads(roots)
    cache_plan(new_plan, cache)
    assert new_plan.fact("long").object.same_object(old_plan.fact("long").object)
    assert not new_plan.fact("alias").object.same_object(old_plan.fact("alias").object)
    assert not new_plan.fact("memory").object.same_object(
        old_plan.fact("memory").object
    )

    # Start the old (slow) read, cache the new plan, then let the old finish.
    from fsspec import provenance

    started = threading.Event()
    release = threading.Event()
    real_fetch = provenance._fetch

    def slow_fetch(mount, fact):
        inner = real_fetch(mount, fact)

        def run():
            started.set()
            release.wait(5)
            return inner()

        return run

    monkeypatch.setattr(provenance, "_fetch", slow_fetch)
    result = {}
    thread = threading.Thread(target=lambda: result.update(read_plan(old_plan, roots)))
    thread.start()
    assert started.wait(5)
    cache_plan(new_plan, cache)  # new plan cached while the old read is in flight
    release.set()
    thread.join(5)
    monkeypatch.setattr(provenance, "_fetch", real_fetch)

    assert result == {"long": b"v1-local", "alias": b"v1-local", "memory": b"v1-memory"}
    # The old plan keeps its own objects even though the backends moved on.
    assert read_plan(old_plan, roots) == result
    # The new plan uses each mount's current version.
    assert read_plan(new_plan, roots) == {
        "long": b"v1-local",
        "alias": b"v2-other",
        "memory": b"v2-memory",
    }


def test_old_plan_does_not_use_alias_republished_elsewhere(dirs, fses):
    real, alias, other = dirs
    local, _ = fses
    roots = [
        Mount("long", local, str(real)),
        Mount("alias", local, str(alias)),
    ]
    old_plan = plan_reads(roots)
    alias.unlink()
    alias.symlink_to(other)
    assert read_plan(old_plan, roots)["alias"] == b"v1-local"


def test_receipt_matches_ordinary_glob_and_open(dirs, fses, monkeypatch):
    real, alias, _ = dirs
    local, memory = fses
    memory.pipe_file("/sales.csv", b"mem")
    seen_opens = []
    original = local.open

    def counting_open(path, mode="rb", **kwargs):
        if "rb" in mode:
            seen_opens.append(path)
        return original(path, mode, **kwargs)

    monkeypatch.setattr(local, "open", counting_open)
    # A plain glob shows two spellings but not how many reads are needed.
    globbed = [
        local.glob(str(real / "sales.csv")),
        local.glob(str(alias / "sales.csv")),
    ]
    assert len(globbed) == 2
    roots = mounts(local, memory, real, alias)
    plan = plan_reads(roots)
    events = []
    read_plan(plan, roots, observer=events.append)
    assert len(seen_opens) == 1
    assert verify_receipt(plan, len(seen_opens))
    assert len(events) == plan.receipt()["read_count"]


def test_insufficient_alias_proof_keeps_roots_apart(tmp_path):
    left = tmp_path / "left"
    right = tmp_path / "right"
    left.mkdir()
    right.mkdir()
    (left / "sales.csv").write_bytes(b"left")
    (right / "sales.csv").write_bytes(b"right")
    local = LocalFileSystem(skip_instance_cache=True)
    # The same basename in two roots is no proof that the objects are the
    # same, so each root gets its own fact and its own read.
    plan = plan_reads(
        [Mount("left", local, str(left)), Mount("right", local, str(right))]
    )
    assert not plan.fact("left").object.same_object(plan.fact("right").object)
    assert plan.receipt()["read_count"] == 2


def test_caching_layer_delegates_object_identity(dirs):
    from fsspec.implementations.cached import WholeFileCacheFileSystem

    real, alias, other = dirs
    local = LocalFileSystem(skip_instance_cache=True)
    cached = WholeFileCacheFileSystem(fs=local, cache_storage=str(other.parent / "c"))
    plan = plan_reads(
        [
            Mount("plain", local, str(real)),
            Mount("cached", cached, str(alias)),
        ]
    )
    # The cache layer is over the same local files, so it must not make the
    # two roots look like different objects.
    assert plan.fact("plain").object.same_object(plan.fact("cached").object)
    assert plan.receipt()["read_count"] == 1


def test_dirfs_mount_uses_underlying_object_identity(tmp_path):
    from fsspec.implementations.dirfs import DirFileSystem

    real = tmp_path / "real"
    real.mkdir()
    (real / "sales.csv").write_bytes(b"bytes")
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    local = LocalFileSystem(skip_instance_cache=True)
    dir_mount = DirFileSystem(path=str(real), fs=local)
    plan = plan_reads([Mount("dir", dir_mount, ""), Mount("plain", local, str(alias))])
    assert plan.fact("dir").object.same_object(plan.fact("plain").object)
    assert plan.receipt()["read_count"] == 1
