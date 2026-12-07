"""Reproducible receipt for the two-file partition publish scenarios.

Run from the repository root::

    python -m fsspec.tests.publish_receipt

The script writes only to a temporary directory, prints one JSON document and
exits non-zero when any assertion about the observed state fails. Every commit,
discard, listing refresh and the bytes behind each reported name are included,
so the output can be compared with a production incident.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from fsspec.implementations.local import LocalFileOpener, LocalFileSystem


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    return sha(Path(path).read_bytes())


class CachedListingFS(LocalFileSystem):
    protocol = "receipt-local"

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
                self.record("listing-cached", path=path)
                if detail:
                    return [item.copy() for item in cached]
                return [item["name"] for item in cached]
        out = super().ls(path, detail=True, **kwargs)
        self.dircache[key] = [item.copy() for item in out]
        self.record("listing-refreshed", path=path)
        if detail:
            return [item.copy() for item in out]
        return [item["name"] for item in out]

    def invalidate_cache(self, path=None):
        in_transaction = self._intrans
        self.record(
            "listing-invalidated-now"
            if not in_transaction
            else "listing-invalidate-deferred",
            path=path,
        )
        if not in_transaction:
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
        if "r" not in mode:
            self.invalidate_cache(self._parent(self._strip_protocol(path)))
        return super().open(path, mode, *args, **kwargs)


class CommitFailure(OSError):
    pass


@contextmanager
def commit_records(fs, fail_names=()):
    original_commit = LocalFileOpener.commit
    original_discard = LocalFileOpener.discard
    fail_names = set(fail_names)

    def commit(self):
        staged = Path(self.temp)
        staged_sha = file_sha(staged)
        if Path(self.path).name in fail_names:
            fs.record("commit-failed", path=self.path, staged_sha=staged_sha)
            raise CommitFailure(f"controlled failure: {self.path}")
        original_commit(self)
        fs.record(
            "commit-committed",
            path=self.path,
            staged_sha=staged_sha,
            published_sha=file_sha(self.path),
        )

    def discard(self):
        staged = Path(self.temp)
        fs.record(
            "discarded",
            path=self.path,
            staged_sha=file_sha(staged) if staged.exists() else None,
        )
        original_discard(self)

    old_commit, old_discard = LocalFileOpener.commit, LocalFileOpener.discard
    LocalFileOpener.commit = commit
    LocalFileOpener.discard = discard
    fs.events = []
    try:
        yield fs.events
    finally:
        LocalFileOpener.commit = old_commit
        LocalFileOpener.discard = old_discard


def write_files(fs, files):
    for path, data in files.items():
        with fs.open(path, "wb") as f:
            f.write(data)


def listing(fs, part):
    return [
        {"name": Path(item["name"]).name, "size": item["size"]}
        for item in fs.ls(part, detail=True)
    ]


def bytes_for_names(fs, part, names):
    """Hash the actual bytes behind names shown by a possibly cached listing."""
    base = Path(part)
    return {name: file_sha(base / name) for name in names}


def versions():
    return {
        "a1": b"a1|original-a",
        "b1": b"b1|original-b",
        "a2": b"a2|from-X",
        "b2": b"b2|resumed-from-X",
        "a3": b"a3|from-Y",
        "a4": b"a4|normal-a",
        "b4": b"b4|normal-b",
    }


def main():
    v = versions()
    tmp = Path(tempfile.mkdtemp(prefix="fsspec-publish-receipt-"))
    part = tmp / "partition"
    part.mkdir()
    a, b = part / "a", part / "b"
    a.write_bytes(v["a1"])
    b.write_bytes(v["b1"])
    units = {}

    # A reader with an old handle and a cached listing, before any publish.
    fs = CachedListingFS()
    other = CachedListingFS(skip_instance_cache=True)
    old = fs.open(a, "rb")
    old_bytes = old.read()
    units["before"] = {
        "publisher_listing": listing(fs, part),
        "other_client_listing": listing(other, part),
        "backend": {"a": file_sha(a), "b": file_sha(b)},
        "old_handle": {"a": sha(old_bytes)},
    }

    # X: a2 commits, b2 fails. Then Y: a3 on the same cached instance.
    with commit_records(fs, fail_names={"b"}) as x_events:
        try:
            with fs.transaction:
                write_files(fs, {a: v["a2"], b: v["b2"]})
        except CommitFailure:
            pass
    with commit_records(fs) as y_events:
        with fs.transaction:
            write_files(fs, {a: v["a3"]})

    old.seek(0)
    old_again = old.read()
    cached_other = listing(other, part)
    fresh_other = [
        {"name": Path(item["name"]).name, "size": item["size"]}
        for item in other.ls(part, detail=True, refresh=True)
    ]
    units["after_x_and_y"] = {
        "x_events": x_events,
        "y_events": y_events,
        "publisher_listing": listing(fs, part),
        "other_client_listing_before_refresh": cached_other,
        "other_client_listing_after_refresh": fresh_other,
        "backend": {"a": file_sha(a), "b": file_sha(b)},
        "backend_bytes": {"a": a.read_bytes().decode(), "b": b.read_bytes().decode()},
        "bytes_behind_each_cached_name": bytes_for_names(
            other, part, [item["name"] for item in cached_other]
        ),
        "old_handle": {"first_read": sha(old_bytes), "second_read": sha(old_again)},
    }

    # Resume contracts: b2 against a2 is rejected after a3; against a3 it goes.
    # a2 and a3 are already published; this unit only replays b2's two
    # declarations against the actual published a version.
    fs.pipe_file(a, v["a2"])
    fs.pipe_file(a, v["a3"])
    actual_a_sha = file_sha(a)
    units["resume"] = {
        "actual_a": {"sha": actual_a_sha, "bytes": a.read_bytes().decode()},
        "must_pair_with_a2": {
            "declared_requirement": "a must be exactly a2",
            "verdict": "reject" if actual_a_sha != sha(v["a2"]) else "publish",
            "declared_a2_sha": sha(v["a2"]),
            "observed_a_sha": actual_a_sha,
        },
        "can_pair_with_a3": {
            "declared_requirement": "a may be the already published a3",
            "verdict": "publish" if actual_a_sha == sha(v["a3"]) else "reject",
            "declared_a3_sha": sha(v["a3"]),
            "observed_a_sha": actual_a_sha,
        },
    }
    with commit_records(fs) as resume_events:
        with fs.transaction:
            write_files(fs, {b: v["b2"]})
    units["resume"]["events"] = resume_events
    units["resume"]["backend_after"] = {
        "a": file_sha(a),
        "b": file_sha(b),
        "a_bytes": a.read_bytes().decode(),
        "b_bytes": b.read_bytes().decode(),
    }

    # Context exits: one abort before commit, one publishing both files.
    tmp2 = tmp / "abort"
    tmp2.mkdir()
    (tmp2 / "a").write_bytes(v["a1"])
    (tmp2 / "b").write_bytes(v["b1"])
    fs2 = CachedListingFS()
    fs2.ls(tmp2, refresh=False)
    with commit_records(fs2) as abort_events:
        try:
            with fs2.transaction:
                write_files(fs2, {tmp2 / "a": v["a2"], tmp2 / "b": v["b2"]})
                raise RuntimeError("abort before exit")
        except RuntimeError:
            pass
    units["context_abort_before_exit"] = {
        "events": abort_events,
        "backend": {"a": file_sha(tmp2 / "a"), "b": file_sha(tmp2 / "b")},
        "listing": listing(fs2, tmp2),
    }
    tmp3 = tmp / "both"
    tmp3.mkdir()
    (tmp3 / "a").write_bytes(v["a1"])
    (tmp3 / "b").write_bytes(v["b1"])
    fs3 = CachedListingFS()
    fs3.ls(tmp3, refresh=False)
    with commit_records(fs3) as both_events:
        with fs3.transaction:
            write_files(fs3, {tmp3 / "a": v["a2"], tmp3 / "b": v["b2"]})
    units["context_both_commit"] = {
        "events": both_events,
        "backend": {"a": file_sha(tmp3 / "a"), "b": file_sha(tmp3 / "b")},
        "listing": listing(fs3, tmp3),
    }

    # Legacy start_transaction/end_transaction normal job, with its receipt.
    fs4 = CachedListingFS()
    fs4.ls(part, refresh=False)
    with commit_records(fs4) as legacy_events:
        fs4.start_transaction()
        try:
            write_files(fs4, {a: v["a4"], b: v["b4"]})
            fs4.end_transaction()
        except Exception:
            fs4.end_transaction()
            raise
    units["legacy_normal_job"] = {
        "events": legacy_events,
        "backend": {"a": file_sha(a), "b": file_sha(b)},
        "backend_bytes": {"a": a.read_bytes().decode(), "b": b.read_bytes().decode()},
        "listing": listing(fs4, part),
    }

    receipt = {
        "fixture_sha": {name: sha(data) for name, data in v.items()},
        "units": units,
        "assertions": {
            "a3_not_regressed_to_a2": file_sha(a) == sha(v["a4"]),
            "b1_untouched_by_x": units["after_x_and_y"]["backend_bytes"]["b"]
            == v["b1"].decode(),
            "old_handle_stayed_a1": units["after_x_and_y"]["old_handle"]["second_read"]
            == sha(v["a1"]),
            "strict_resume_rejected": units["resume"]["must_pair_with_a2"]["verdict"]
            == "reject",
            "relaxed_resume_published": units["resume"]["can_pair_with_a3"]["verdict"]
            == "publish",
        },
    }
    receipt["tmpdir"] = os.fspath(tmp)
    assert all(receipt["assertions"].values()), receipt["assertions"]
    print(json.dumps(receipt, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
