import hashlib
import json

import pytest

from fsspec.manifest import LEGACY_KEY, RELEASE_KEY, ManifestStore


def sha(data):
    return hashlib.sha256(data).hexdigest()


# Per-partition object contents and sources. Q deliberately shares object
# names and versions with P but has different content, so any digest
# leaking across partitions is detectable.
OBJECTS = {
    "P": {
        ("a", "v8"): (b"P/a/v8 content", "src://P/a/v8"),
        ("a", "v9"): (b"P/a/v9 content", "src://P/a/v9"),
        ("a", "v10"): (b"P/a/v10 content", "src://P/a/v10"),
        ("b", "v2"): (b"P/b/v2 content", "src://P/b/v2"),
    },
    "Q": {
        ("a", "v8"): (b"Q/a/v8 content", "src://Q/a/v8"),
        ("a", "v9"): (b"Q/a/v9 content", "src://Q/a/v9"),
        ("b", "v2"): (b"Q/b/v2 content", "src://Q/b/v2"),
    },
}


@pytest.fixture
def partitions(tmp_path):
    import fsspec

    fs = fsspec.filesystem("file")
    stores = {}
    for part in ("P", "Q"):
        mapper = fs.get_mapper(str(tmp_path / part), create=True)
        # initial state: pure legacy manifest, as written by an old producer
        mapper[LEGACY_KEY] = json.dumps({"a": "v8", "b": "v2"}).encode()
        stores[part] = ManifestStore(mapper)
    return stores


def resolver_for(part):
    def resolve(name, version):
        return OBJECTS[part][(name, version)]

    return resolve


def old_client_read(store):
    """What a legacy consumer sees: the raw manifest key only."""
    return json.loads(store.mapper[LEGACY_KEY].decode())


def old_client_write(store, versions):
    """A legacy producer knows nothing but the manifest key."""
    store.mapper[LEGACY_KEY] = json.dumps(versions).encode()


def keys(store):
    return set(store.mapper)


def test_migration_with_interrupts_rollback_and_reupgrade(partitions):
    P, Q = partitions["P"], partitions["Q"]
    resolve_p = resolver_for("P")
    resolve_q = resolver_for("Q")

    # --- baseline: legacy-only state -------------------------------------
    assert keys(P) == {"manifest"}
    assert old_client_read(P) == {"a": "v8", "b": "v2"}
    entries = P.read_release(resolve_p)
    assert entries["a"] == {
        "version": "v8",
        "digest": sha(b"P/a/v8 content"),
        "source": "src://P/a/v8",
        "origin": "confirmed",
    }
    assert entries["b"]["origin"] == "confirmed"

    # --- interrupt 1: crash mid-migration, after staging pending keys ----
    target = {"a": "v9", "b": "v2"}
    staged = P.stage(target, resolve_p)
    # ... crash before commit ...
    assert keys(P) == {"manifest", "pending/a", "pending/b"}
    assert old_client_read(P) == {"a": "v8", "b": "v2"}
    entries = P.read_release(resolve_p)
    assert {k: v["version"] for k, v in entries.items()} == {"a": "v8", "b": "v2"}

    # --- resume: restage (idempotent) and commit the release key ---------
    assert P.stage(target, resolve_p) == staged
    P.commit(target, staged)
    # release committed but legacy manifest not yet flipped: both
    # generations still see the old published versions
    assert keys(P) == {"manifest", "pending/a", "pending/b", "release"}
    assert old_client_read(P) == {"a": "v8", "b": "v2"}
    entries = P.read_release(resolve_p)
    assert entries["a"]["version"] == "v8"
    assert entries["b"] == {
        "version": "v2",
        "digest": sha(b"P/b/v2 content"),
        "source": "src://P/b/v2",
        "origin": "bound",
    }

    # --- publish: legacy manifest flips last, atomically -----------------
    P.write_versions(target)
    assert old_client_read(P) == {"a": "v9", "b": "v2"}
    entries = P.read_release(resolve_p)
    assert entries["a"] == {
        "version": "v9",
        "digest": sha(b"P/a/v9 content"),
        "source": "src://P/a/v9",
        "origin": "bound",
    }
    assert entries["b"]["origin"] == "bound"

    # --- interrupt 2: crash after publish, before pending-key cleanup ----
    # ... crash ... staged keys linger but are never consulted
    assert keys(P) == {"manifest", "pending/a", "pending/b", "release"}
    assert old_client_read(P) == {"a": "v9", "b": "v2"}
    assert P.read_release(resolve_p)["a"]["version"] == "v9"
    P.cleanup()
    assert keys(P) == {"manifest", "release"}
    assert old_client_read(P) == {"a": "v9", "b": "v2"}
    assert P.read_release(resolve_p)["a"]["digest"] == sha(b"P/a/v9 content")

    # --- Q: new digests only half written, must not see P's data ---------
    # Q's migration stalled after staging just one of its two objects.
    entry_qa = ManifestStore.confirm_entry("a", "v9", resolve_q)
    Q.mapper["pending/a"] = json.dumps(entry_qa).encode()
    assert keys(Q) == {"manifest", "pending/a"}
    assert old_client_read(Q) == {"a": "v8", "b": "v2"}
    entries_q = Q.read_release(resolve_q)
    assert {k: v["version"] for k, v in entries_q.items()} == {"a": "v8", "b": "v2"}
    # Q confirms from its own content and sources, never P's bindings
    assert entries_q["a"]["digest"] == sha(b"Q/a/v8 content")
    assert entries_q["a"]["source"] == "src://Q/a/v8"
    assert entries_q["a"]["digest"] != sha(b"P/a/v8 content")

    # --- rollback: an old producer writes the follow-up v10 manifest -----
    old_client_write(P, {"a": "v10", "b": "v2"})
    assert old_client_read(P) == {"a": "v10", "b": "v2"}
    entries = P.read_release(resolve_p)
    # v10 is unknown to the published release: confirmed only from its
    # actual content and source, not copied from the stale v9 binding
    assert entries["a"] == {
        "version": "v10",
        "digest": sha(b"P/a/v10 content"),
        "source": "src://P/a/v10",
        "origin": "confirmed",
    }
    assert entries["a"]["digest"] != sha(b"P/a/v9 content")
    # v2 was already bound by the published release: reused as-is
    assert entries["b"] == {
        "version": "v2",
        "digest": sha(b"P/b/v2 content"),
        "source": "src://P/b/v2",
        "origin": "bound",
    }

    # --- re-upgrade: publish v10 through the new-generation path ---------
    previous_b = P.bound_entries()["b"]
    published = P.publish({"a": "v10", "b": "v2"}, resolve_p)
    assert published["b"] == previous_b  # binding reused, not recomputed
    assert published["a"] == {
        "version": "v10",
        "digest": sha(b"P/a/v10 content"),
        "source": "src://P/a/v10",
    }
    P.cleanup()
    assert keys(P) == {"manifest", "release"}
    assert old_client_read(P) == {"a": "v10", "b": "v2"}
    entries = P.read_release(resolve_p)
    assert entries["a"]["origin"] == "bound"
    assert entries["a"]["digest"] == sha(b"P/a/v10 content")
    release = json.loads(P.mapper[RELEASE_KEY].decode())
    assert release["versions"] == {"a": "v10", "b": "v2"}
    assert release["entries"]["a"]["source"] == "src://P/a/v10"

    # Q stayed untouched throughout P's whole migration cycle
    assert old_client_read(Q) == {"a": "v8", "b": "v2"}
    assert keys(Q) == {"manifest", "pending/a"}
