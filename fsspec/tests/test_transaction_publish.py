from __future__ import annotations

import hashlib
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from fsspec.implementations.local import LocalFileOpener, LocalFileSystem
from fsspec.tests.conftest import win


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    return sha256_bytes(Path(path).read_bytes())


class ListingCachedLocalFileSystem(LocalFileSystem):
    """Local filesystem with an opt-in directory listing cache.

    Real backends such as FTP, DBFS and GitHub keep ``ls()`` results in
    ``self.dircache``. LocalFileSystem does not, so this small subclass makes
    the same stale-listing conditions reproducible without a network server.
    It also records cache and commit events, which is the receipt used below.
    """

    protocol = "listing-local"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.events = []

    def record(self, event, **details):
        self.events.append({"event": event, **details})

    def ls(self, path, detail=True, refresh=False, **kwargs):
        path = self._strip_protocol(path)
        key = path.rstrip("/")
        if not refresh:
            try:
                cached = self.dircache[key]
            except KeyError:
                pass
            else:
                self.record("ls-cache-hit", path=path)
                if detail:
                    return [item.copy() for item in cached]
                return [item["name"] for item in cached]
        out = super().ls(path, detail=True, **kwargs)
        self.dircache[key] = [item.copy() for item in out]
        self.record("ls-cache-fill", path=path)
        if detail:
            return [item.copy() for item in out]
        return [item["name"] for item in out]

    def invalidate_cache(self, path=None):
        queued = self._intrans
        self.record(
            "cache-invalidate-queued" if queued else "cache-invalidate-applied",
            path=path,
        )
        if not queued:
            if path is None:
                self.dircache.clear()
            else:
                path = self._strip_protocol(path).rstrip("/")
                for key in list(self.dircache):
                    if key == path or key.startswith(path + "/"):
                        del self.dircache[key]
                self.dircache.pop(self._parent(path), None)
        super().invalidate_cache(path)

    def open(self, path, mode="rb", *args, **kwargs):
        # LocalFileSystem has no listings cache of its own, so invalidate the
        # way a dircache-backed backend does when a write is opened. While in
        # a transaction the base class defers this until the transaction ends.
        if "r" not in mode:
            self.invalidate_cache(self._parent(self._strip_protocol(path)))
        return super().open(path, mode, *args, **kwargs)


class ControlledCommitError(OSError):
    pass


@contextmanager
def commit_receipts(monkeypatch, fs, fail_names=()):
    """Record what each deferred LocalFileOpener commits or discards.

    A failed commit leaves its staged temporary file in place for the
    transaction cleanup to discard, exactly as a backend commit error does.
    """
    original_commit = LocalFileOpener.commit
    original_discard = LocalFileOpener.discard
    fail_names = set(fail_names)

    def commit(self):
        temp = Path(self.temp)
        name = Path(self.path).name
        temp_sha = sha256_file(temp)
        if name in fail_names:
            fs.record("commit-failed", path=self.path, temp=str(temp), sha256=temp_sha)
            raise ControlledCommitError(f"controlled commit failure: {self.path}")
        original_commit(self)
        fs.record(
            "commit-succeeded",
            path=self.path,
            temp=str(temp),
            sha256=temp_sha,
            target_sha256=sha256_file(self.path),
        )

    def discard(self):
        temp = Path(self.temp)
        fs.record(
            "discard",
            path=self.path,
            temp=str(temp),
            sha256=sha256_file(temp) if temp.exists() else None,
        )
        original_discard(self)

    monkeypatch.setattr(LocalFileOpener, "commit", commit)
    monkeypatch.setattr(LocalFileOpener, "discard", discard)
    yield fs.events


@contextmanager
def write_files(fs, files):
    for path, payload in files.items():
        with fs.open(path, "wb") as f:
            f.write(payload)


def listing_sizes(fs, path):
    return {Path(item["name"]).name: item["size"] for item in fs.ls(path, detail=True)}


def listing_hashes(fs, path):
    """Read every listed path through a fresh handle and hash its bytes."""
    return {
        Path(item["name"]).name: sha256_bytes(fs.cat_file(item["name"]))
        for item in fs.ls(path, detail=True)
    }


def write_payloads(root):
    part = root / "partition"
    part.mkdir()
    versions = {
        "a1": b"a1|original-a|",
        "b1": b"b1|original-b|",
        "a2": b"a2|published-by-X-before-b2-failed|",
        "b2": b"b2|staged-by-X-and-later-resumed|",
        "a3": b"a3|published-by-Y-after-X-ended|",
        "a4": b"a4|normal-job-a|",
        "b4": b"b4|normal-job-b|",
    }
    (part / "a").write_bytes(versions["a1"])
    (part / "b").write_bytes(versions["b1"])
    return part, versions


@pytest.mark.skipif(win, reason="old POSIX handles keep the replaced inode")
def test_partial_publish_receipts_and_stale_views(tmp_path, monkeypatch):
    part, versions = write_payloads(tmp_path)
    a, b = part / "a", part / "b"
    fs = ListingCachedLocalFileSystem()
    # A separate client instance that keeps its own (uninvalidated) listing.
    other = ListingCachedLocalFileSystem(skip_instance_cache=True)

    # The old reader opens a1 and fills both clients' directory caches.
    old_handle = fs.open(a, "rb")
    assert old_handle.read() == versions["a1"]
    assert listing_sizes(fs, part) == {
        "a": len(versions["a1"]),
        "b": len(versions["b1"]),
    }
    assert listing_sizes(other, part) == listing_sizes(fs, part)

    # Job X: a2 commits, b2 fails at commit.
    with commit_receipts(monkeypatch, fs, fail_names={"b"}):
        with pytest.raises(ControlledCommitError):
            with fs.transaction:
                write_files(fs, {a: versions["a2"], b: versions["b2"]})

    # The journal proves a2 committed and b2 was discarded.
    commits = [e for e in fs.events if e["event"].startswith("commit-")]
    discards = [e for e in fs.events if e["event"] == "discard"]
    assert [e["path"] for e in commits if e["event"] == "commit-succeeded"] == [str(a)]
    assert [e["path"] for e in commits if e["event"] == "commit-failed"] == [str(b)]
    assert [e["path"] for e in discards] == [str(b)]
    assert commits[0]["sha256"] == sha256_bytes(versions["a2"])
    assert commits[0]["target_sha256"] == sha256_bytes(versions["a2"])
    assert discards[0]["sha256"] == sha256_bytes(versions["b2"])

    # Actual backend bytes: a is a2, b is still b1.
    assert a.read_bytes() == versions["a2"]
    assert b.read_bytes() == versions["b1"]

    # Publisher's cache was repaired by the transaction exit path.
    assert listing_sizes(fs, part) == {
        "a": len(versions["a2"]),
        "b": len(versions["b1"]),
    }
    # Another client never saw the invalidation: its cached listing keeps old sizes.
    assert listing_sizes(other, part) == {
        "a": len(versions["a1"]),
        "b": len(versions["b1"]),
    }

    # Three different "old-looking" observations, told apart by comparing
    # listing metadata with bytes read through new and old handles:
    # 1) b is truly uncommitted: both listing and fresh bytes are b1.
    assert other.cat_file(b) == versions["b1"]
    # 2) a's listing is stale: size says a1, fresh bytes say a2.
    assert listing_sizes(other, part)["a"] == len(versions["a1"])
    assert sha256_bytes(other.cat_file(a)) == sha256_bytes(versions["a2"])
    # 3) the held handle is stale: it returns a1 even though backend is a2.
    old_handle.seek(0)
    handle_bytes = old_handle.read()
    assert sha256_bytes(handle_bytes) == sha256_bytes(versions["a1"])
    assert sha256_bytes(fs.cat_file(a)) == sha256_bytes(versions["a2"])

    # Displayed through the same ls() interface, only the metadata differs.
    display = {
        "names": sorted(listing_sizes(other, part)),
        "sizes": listing_sizes(other, part),
    }
    assert display["names"] == ["a", "b"]
    assert display["sizes"]["a"] != len(versions["a2"])


@pytest.mark.skipif(win, reason="old POSIX handles keep the replaced inode")
def test_same_instance_y_publish_does_not_regress_a3(tmp_path, monkeypatch):
    part, versions = write_payloads(tmp_path)
    a, b = part / "a", part / "b"
    fs = ListingCachedLocalFileSystem()
    assert ListingCachedLocalFileSystem() is fs  # same cached instance
    old_handle = fs.open(a, "rb")
    fs.ls(part, refresh=False)
    assert old_handle.read() == versions["a1"]

    with commit_receipts(monkeypatch, fs, fail_names={"b"}):
        with pytest.raises(ControlledCommitError):
            with fs.transaction:
                write_files(fs, {a: versions["a2"], b: versions["b2"]})

    # Job Y runs on the same cached instance and publishes a3.
    with commit_receipts(monkeypatch, fs):
        with fs.transaction:
            write_files(fs, {a: versions["a3"]})

    assert a.read_bytes() == versions["a3"]
    assert b.read_bytes() == versions["b1"]
    old_handle.seek(0)
    assert old_handle.read() == versions["a1"]
    assert fs.cat_file(a) == versions["a3"]
    assert listing_sizes(fs, part) == {
        "a": len(versions["a3"]),
        "b": len(versions["b1"]),
    }


def resume_verdict(required_a_sha256, actual_a_sha256):
    """A b2 resume publishes only when the actual a bytes are the declared ones."""
    return "publish" if actual_a_sha256 == required_a_sha256 else "reject"


@pytest.mark.skipif(win, reason="old POSIX handles keep the replaced inode")
def test_resume_contracts_against_actual_a_version(tmp_path, monkeypatch):
    part, versions = write_payloads(tmp_path)
    a, b = part / "a", part / "b"
    fs = ListingCachedLocalFileSystem()
    fs.pipe_file(a, versions["a2"])
    fs.pipe_file(a, versions["a3"])  # Y already published over X's a2

    # b2 declares "must be paired with a2": actual a is a3, so reject.
    strict = resume_verdict(sha256_bytes(versions["a2"]), sha256_file(a))
    assert strict == "reject"
    assert b.read_bytes() == versions["b1"]
    assert sha256_file(a) == sha256_bytes(versions["a3"])

    # b2 declares "can be paired with the already published a3": publish b2.
    relaxed = resume_verdict(sha256_bytes(versions["a3"]), sha256_file(a))
    assert relaxed == "publish"

    with commit_receipts(monkeypatch, fs) as events:
        with fs.transaction:
            write_files(fs, {b: versions["b2"]})
    succeeded = [e for e in events if e["event"] == "commit-succeeded"]
    assert [e["path"] for e in succeeded] == [str(b)]
    assert succeeded[0]["target_sha256"] == sha256_bytes(versions["b2"])
    assert a.read_bytes() == versions["a3"]
    assert b.read_bytes() == versions["b2"]
    assert sha256_file(a) == sha256_bytes(versions["a3"])


@contextmanager
def publish_with_context(fs, files):
    with fs.transaction:
        write_files(fs, files)


@contextmanager
def publish_legacy(fs, files):
    fs.start_transaction()
    try:
        write_files(fs, files)
        fs.end_transaction()
    except Exception:
        fs.end_transaction()
        raise


@pytest.mark.parametrize("fail_before_exit", [True, False])
def test_context_exit_cache_invalidation_timing(
    tmp_path, monkeypatch, fail_before_exit
):
    part, versions = write_payloads(tmp_path)
    a, b = part / "a", part / "b"
    fs = ListingCachedLocalFileSystem()
    fs.ls(part, refresh=False)

    error = (
        pytest.raises(RuntimeError, match="abort")
        if fail_before_exit
        else nullcontext()
    )
    with commit_receipts(monkeypatch, fs) as events:
        with error:
            with fs.transaction:
                write_files(fs, {a: versions["a2"], b: versions["b2"]})
                if fail_before_exit:
                    raise RuntimeError("abort")

    queued = [e for e in events if e["event"] == "cache-invalidate-queued"]
    applied = [e for e in events if e["event"] == "cache-invalidate-applied"]
    assert queued  # writes during the transaction only queue invalidation
    assert applied  # the exit path drains them after commit/discard
    assert fs._intrans is False
    assert fs._transaction is None

    if fail_before_exit:
        assert a.read_bytes() == versions["a1"]
        assert b.read_bytes() == versions["b1"]
        assert [e["path"] for e in events if e["event"] == "discard"] == [
            str(a),
            str(b),
        ]
        assert not [e for e in events if e["event"] == "commit-succeeded"]
    else:
        assert a.read_bytes() == versions["a2"]
        assert b.read_bytes() == versions["b2"]
        assert [e["path"] for e in events if e["event"] == "commit-succeeded"] == [
            str(a),
            str(b),
        ]
    assert listing_sizes(fs, part) == {
        "a": len(versions["a1"] if fail_before_exit else versions["a2"]),
        "b": len(versions["b1"] if fail_before_exit else versions["b2"]),
    }


@pytest.mark.skipif(win, reason="old POSIX handles keep the replaced inode")
def test_legacy_start_end_job_and_normal_receipt(tmp_path, monkeypatch):
    part, versions = write_payloads(tmp_path)
    a, b = part / "a", part / "b"
    fs = ListingCachedLocalFileSystem()
    fs.ls(part, refresh=False)
    old_handle = fs.open(a, "rb")
    assert old_handle.read() == versions["a1"]

    with commit_receipts(monkeypatch, fs) as events:
        publish_legacy(fs, {a: versions["a4"], b: versions["b4"]})

    assert a.read_bytes() == versions["a4"]
    assert b.read_bytes() == versions["b4"]
    old_handle.seek(0)
    assert old_handle.read() == versions["a1"]
    assert [e["path"] for e in events if e["event"] == "commit-succeeded"] == [
        str(a),
        str(b),
    ]
    assert not [e for e in events if e["event"] == "discard"]
    assert fs._intrans is False
    assert fs._transaction is None
    assert listing_sizes(fs, part) == {
        "a": len(versions["a4"]),
        "b": len(versions["b4"]),
    }


def test_end_transaction_survives_commit_failure(tmp_path, monkeypatch):
    part, versions = write_payloads(tmp_path)
    a, b = part / "a", part / "b"
    fs = ListingCachedLocalFileSystem()
    fs.ls(part, refresh=False)

    with commit_receipts(monkeypatch, fs, fail_names={"b"}) as events:
        with pytest.raises(ControlledCommitError):
            publish_legacy(fs, {a: versions["a2"], b: versions["b2"]})

    assert fs._intrans is False
    assert fs._transaction is None
    assert [e["path"] for e in events if e["event"] == "commit-succeeded"] == [str(a)]
    assert [e["path"] for e in events if e["event"] == "discard"] == [str(b)]
    assert [e for e in events if e["event"] == "cache-invalidate-applied"]
    assert listing_sizes(fs, part) == {
        "a": len(versions["a2"]),
        "b": len(versions["b1"]),
    }
    assert a.read_bytes() == versions["a2"]
    assert b.read_bytes() == versions["b1"]
