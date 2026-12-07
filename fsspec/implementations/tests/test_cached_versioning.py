"""Regression tests for versioned offline archive caches.

Two independent processes (modelled here by two ``filecache`` instances that
share one ``cache_storage`` directory) sit on top of a filecache with version
checking enabled. A pre-warmed ``simplecache`` acts as the approved offline
copy. The bytes behind an original path can be republished at a new version at
any time.

The guarantees locked in here are:

* an already-open read handle stays pinned to the version it was handed;
* a half-finished download of a newer version never replaces the old copy and
  is never recorded as a complete, version-checked cache entry;
* the next ordinary open is the first point at which the new version is
  confirmed;
* text reads reinterpret the same cached bytes afresh on every call
  (compression, encoding and newline), and an interpretation failure belongs
  to that call only - the true raw bytes stay in the cache and byte-exact
  binary reads keep working.

The failures are driven by a local stand-in filesystem and deterministic
state (content-hash ukeys, an injected half-download); nothing relies on
sleeping or on timing.
"""

from __future__ import annotations

import gzip
import os
from contextlib import contextmanager
from hashlib import sha256
from types import SimpleNamespace

import fsspec
import pytest
from fsspec.implementations.local import LocalFileSystem


class VersionedLocalFileSystem(LocalFileSystem):
    """Local filesystem stand-in with content-based versions.

    ``ukey`` hashes the actual bytes, so ``check_files=True`` rejects a cache
    entry as soon as the bytes at a path change. ``get_file`` can be made to
    write only the first ``halt_after`` bytes and then fail, modelling a
    download that stops halfway without any thread or timing coordination.
    """

    protocol = "versioned-local"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.halt_after = None
        self.last_partial_size = None
        self.downloads = []

    def ukey(self, path):
        return sha256(self.cat_file(path)).hexdigest()

    def get_file(self, rpath, lpath, callback=None, **kwargs):
        self.downloads.append(self._strip_protocol(rpath))
        if self.halt_after is None:
            return super().get_file(rpath, lpath, callback=callback, **kwargs)
        data = self.cat_file(rpath)
        self.last_partial_size = min(self.halt_after, len(data))
        with open(lpath, "wb") as partial:
            partial.write(data[: self.halt_after])
        raise OSError("controlled download halt")


def _versioned_payload(marker, size):
    # Repetitive, newline-terminated text so gzip output length is stable; the
    # v2 marker contains non-ASCII bytes so a wrong text encoding is detectable.
    out = ""
    index = 0
    while len(out.encode("utf-8")) < size:
        out += f"{marker} ligne {index:04d}\r\n"
        index += 1
    return out.encode("utf-8")[:size]


@pytest.fixture
def archive_store(tmp_path):
    size = 774
    v1_payload = _versioned_payload("v1-alpha-aa", size)
    v2_payload = _versioned_payload("v2-bêta-çé", size)
    v1_gz = gzip.compress(v1_payload, mtime=0)
    v2_gz = gzip.compress(v2_payload, mtime=0)

    # The two real gzip revisions must be interchangeable at the storage
    # level: identical payload and compressed sizes, different contents.
    assert len(v1_payload) == len(v2_payload)
    assert len(v1_gz) == len(v2_gz)
    assert v1_gz != v2_gz
    assert all(byte < 128 for byte in v1_payload)
    assert any(byte > 127 for byte in v2_payload)

    source = tmp_path / "source"
    source.mkdir()
    dat = source / "archive.dat"
    dat.write_bytes(v1_gz)

    # An ordinary file wearing a .gz name that is not actually gzip data.
    plain_gz = source / "note.gz"
    plain_bytes = b"ordinary plain text, not a gzip stream\n" * 6
    plain_gz.write_bytes(plain_bytes)

    return SimpleNamespace(
        dat=str(dat),
        plain_gz=str(plain_gz),
        v1_payload=v1_payload,
        v2_payload=v2_payload,
        v1_gz=v1_gz,
        v2_gz=v2_gz,
        plain_bytes=plain_bytes,
        file_cache=str(tmp_path / "filecache"),
        simple_cache=str(tmp_path / "simplecache"),
        backend=VersionedLocalFileSystem(skip_instance_cache=True),
    )


def _filecache(store, **kwargs):
    options = {
        "fs": store.backend,
        "cache_storage": store.file_cache,
        "check_files": True,
        # Version staleness comes only from the ukey comparison, never from
        # wall-clock expiry or time-based metadata reloads.
        "cache_check": False,
        "expiry_time": 0,
        "skip_instance_cache": True,
    }
    options.update(kwargs)
    return fsspec.filesystem("filecache", **options)


def _simplecache(store, **kwargs):
    options = {
        "fs": store.backend,
        "cache_storage": store.simple_cache,
        "skip_instance_cache": True,
    }
    options.update(kwargs)
    return fsspec.filesystem("simplecache", **options)


@contextmanager
def _offline(store):
    """Make any attempt to reach the origin fail for the duration of the block."""
    original_get_file = store.backend.get_file

    def no_backend(*args, **kwargs):
        raise AssertionError("a warm offline cache must not touch the origin")

    store.backend.get_file = no_backend
    try:
        yield
    finally:
        store.backend.get_file = original_get_file


def test_partial_new_version_does_not_poison_shared_cache(archive_store):
    store = archive_store
    dat = store.dat
    process_a = _filecache(store)

    # A warms the cache on v1 and keeps the read handle open after consuming
    # half of the decompressed payload.
    reader = process_a.open(dat, "rb", compression="gzip")
    v1_half = reader.read(len(store.v1_payload) // 2)

    # The approved offline simplecache is also warmed at v1, while v1 is
    # still the published version.
    offline = _simplecache(store)
    with offline.open(dat, "rb", compression="gzip") as f:
        assert f.read() == store.v1_payload

    # The origin path is republished at v2, at the same on-disk size.
    with open(dat, "wb") as remote:
        remote.write(store.v2_gz)

    # B is a second process, opening the same cache storage with a cold
    # in-memory view; the ukey check tells it the cached copy is stale.
    process_b = _filecache(store)
    key = process_b._strip_protocol(dat)
    assert process_b._check_file(key) is False
    cached_uid = process_b._metadata.cached_files[-1][key]["uid"]
    assert cached_uid != process_b.fs.ukey(key)

    # ...and the warm simplecache keeps serving v1 with the origin unreachable.
    with _offline(store):
        with offline.open(
            dat, "rt", compression="gzip", encoding="utf-8", newline=""
        ) as f:
            assert f.read().encode("utf-8") == store.v1_payload

    # B discovers the real v2, but the controlled download stops halfway.
    # The failure is raised by open() itself: no read handle is returned.
    store.backend.halt_after = len(store.v2_gz) // 2
    with pytest.raises(OSError, match="controlled download halt"):
        process_b.open(dat, "rb")
    store.backend.halt_after = None
    assert store.backend.last_partial_size == len(store.v2_gz) // 2
    assert store.backend.last_partial_size < len(store.v2_gz)

    # The half download is invisible: no temp parts, only the complete v1
    # copy remains on disk, and B still does not treat the path as cached.
    entries = sorted(os.listdir(store.file_cache))
    assert entries == sorted(["cache", process_b._mapper(key)])
    assert not any(name.endswith(".part") for name in entries)
    assert process_b._check_file(key) is False
    cached_file = os.path.join(store.file_cache, process_b._mapper(key))
    assert open(cached_file, "rb").read() == store.v1_gz

    # A's still-open handle finishes and reads only the v1 it was handed.
    assert v1_half + reader.read() == store.v1_payload
    reader.close()

    # B's next ordinary open is the first point at which v2 gets confirmed.
    downloads_before = len(store.backend.downloads)
    with process_b.open(dat, "rb", compression="gzip") as confirmed:
        assert confirmed.read() == store.v2_payload
    assert len(store.backend.downloads) == downloads_before + 1

    detail, fn = process_b._check_file(key)
    assert detail["blocks"] is True
    assert detail["uid"] == store.backend.ukey(key)
    assert open(fn, "rb").read() == store.v2_gz


def test_text_interpretation_failure_isolated_from_cached_bytes(archive_store):
    store = archive_store
    dat = store.dat

    # Warm the approved offline copy at v1 before the origin moves to v2.
    offline = _simplecache(store)
    with offline.open(dat, "rb", compression="gzip") as f:
        assert f.read() == store.v1_payload

    with open(dat, "wb") as remote:
        remote.write(store.v2_gz)

    # The simplecache keeps answering v1 offline even though the origin is v2.
    with _offline(store):
        with offline.open(
            dat, "rt", compression="gzip", encoding="utf-8", newline=""
        ) as f:
            assert f.read().encode("utf-8") == store.v1_payload

    fs = _filecache(store)
    key = fs._strip_protocol(dat)

    # v2 downloads completely and is recorded as a complete, checked entry.
    with fs.open(dat, "rb", compression="gzip") as f:
        assert f.read() == store.v2_payload
    detail, fn = fs._check_file(key)
    assert detail["blocks"] is True
    assert detail["uid"] == fs.fs.ukey(key)
    dat_downloads_after_warm = store.backend.downloads.count(key)

    # Wrong encoding: open() returns a real text receipt, only the read fails.
    text_handle = fs.open(dat, "rt", compression="gzip", encoding="ascii")
    try:
        with pytest.raises(UnicodeDecodeError):
            text_handle.read()
    finally:
        text_handle.close()

    # Wrong compression codec on the same bytes: same receipt/failure split.
    bz2_handle = fs.open(dat, "rb", compression="bz2")
    try:
        with pytest.raises(OSError, match="Invalid data stream"):
            bz2_handle.read()
    finally:
        bz2_handle.close()

    # The plain .gz file: "infer" selects gzip from the suffix, and reading
    # the non-gzip bytes fails even though the open itself succeeds.
    with fs.open(store.plain_gz, "rb") as f:
        assert f.read() == store.plain_bytes
    gz_handle = fs.open(store.plain_gz, "rb", compression="infer")
    try:
        with pytest.raises(OSError):  # gzip.BadGzipFile is an OSError subclass
            gz_handle.read()
    finally:
        gz_handle.close()
    with fs.open(store.plain_gz, "rb") as f:
        assert f.read() == store.plain_bytes

    # Newline options reinterpret the same cached bytes on a per-call basis.
    with fs.open(dat, "rt", compression="gzip", encoding="utf-8") as f:
        universal = f.read()
    with fs.open(
        dat, "rt", compression="gzip", encoding="utf-8", newline=""
    ) as f:
        passthrough = f.read()
    with fs.open(
        dat, "rt", compression="gzip", encoding="utf-8", newline="\r\n"
    ) as f:
        keep_crlf = f.read()
    assert "\r\n" not in universal
    assert "\r\n" in passthrough
    assert universal.replace("\n", "\r\n") == passthrough == keep_crlf

    # None of the failed interpretations triggered a re-download of the
    # archive (the plain .gz probe is a different path)...
    assert store.backend.downloads.count(key) == dat_downloads_after_warm
    # ...the true raw v2 bytes remain byte-exact in the cache and via binary...
    assert open(fn, "rb").read() == store.v2_gz
    with fs.open(dat, "rb") as f:
        assert f.read() == store.v2_gz
    # ...and a correctly parameterised read still decodes v2 in full.
    with fs.open(
        dat, "rt", compression="gzip", encoding="utf-8", newline=""
    ) as f:
        assert f.read().encode("utf-8") == store.v2_payload


def test_cat_failed_download_is_not_recorded(archive_store):
    # cat() fills the cache through a separate bulk-get path that used to
    # publish metadata before the download; a half download there must leave
    # no complete-looking entry in the same instance either.
    store = archive_store
    dat = store.dat
    fs = _filecache(store)
    key = fs._strip_protocol(dat)

    assert fs.cat(dat) == store.v1_gz

    with open(dat, "wb") as remote:
        remote.write(store.v2_gz)

    store.backend.halt_after = len(store.v2_gz) // 2
    with pytest.raises(OSError, match="controlled download halt"):
        fs.cat(dat)
    store.backend.halt_after = None

    assert fs._check_file(key) is False
    assert not any(name.endswith(".part") for name in os.listdir(store.file_cache))

    # The next ordinary cat is the first point at which v2 is confirmed.
    assert fs.cat(dat) == store.v2_gz
    detail, fn = fs._check_file(key)
    assert detail["blocks"] is True
    assert detail["uid"] == store.backend.ukey(key)
    assert open(fn, "rb").read() == store.v2_gz
