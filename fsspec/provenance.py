"""Provenance-aware read planning.

A report may read the same file name from several mounted roots.  A plan
records, for each mount, which *underlying object* the path named, which
*version* of that object the plan pinned, and which single real read (if any)
serves the mount.  Two mounts only share a read when they resolve to the
same object version; equal basenames are never enough.

A plan is built once and then treated as fixed: its facts keep the object
identity and version that were current when it was built, so a long-running
or out-of-order report keeps reading what it resolved.  A new plan resolves
each mount again, independently, and picks up the versions current at that
time.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from .utils import stringify_path, tokenize


@dataclass(frozen=True)
class ObjectIdentity:
    """The underlying object a path actually names.

    ``backend`` identifies the kind of object store and ``token`` is its
    opaque identity for that object.  A ``token`` of ``None`` means the
    backend could not prove an identity; such an object never matches another
    object, not even a path spelled the same way in another mount.

    ``locator`` is the backend's own spelling of the object, for diagnostics
    only.  It is deliberately not part of equality.
    """

    backend: str
    token: str | None = None
    locator: str | None = None

    @property
    def resolved(self) -> bool:
        return self.token is not None

    def same_object(self, other) -> bool:
        return (
            isinstance(other, ObjectIdentity)
            and self.resolved
            and other.resolved
            and self.backend == other.backend
            and self.token == other.token
        )


@dataclass(frozen=True)
class Version:
    """A fixed version of one object.

    ``token`` changes whenever the backend's version of the object changes.
    ``detail`` is opaque backend data sufficient for
    ``fs.read_object(path, version)`` to read this version even after the
    backend path now names a different object or version.
    """

    object: ObjectIdentity
    token: str | None = None
    detail: Any = None

    @property
    def resolved(self) -> bool:
        return self.token is not None


@dataclass(frozen=True)
class Mount:
    """A caller-supplied root.

    ``name`` is the report-visible identity of the mount and is kept in every
    fact, so a source is never inferred from a relative file name.  ``fs`` is
    the filesystem and ``root`` the path inside it that the mount is rooted
    at.  ``relative`` paths are resolved below that root with the
    filesystem's normal ``glob``.
    """

    name: str
    fs: Any = None
    root: str = ""

    def full_path(self, relative) -> str:
        relative = stringify_path(relative)
        if self.fs is None:
            return relative
        if self.root:
            sep = getattr(self.fs, "sep", "/")
            relative = sep.join((self.root.rstrip(sep), relative.lstrip(sep)))
        return self.fs._strip_protocol(relative)


@dataclass(frozen=True)
class MountFact:
    """What one mount independently published for one resolved path."""

    mount: str
    relative: str
    path: str
    object: ObjectIdentity
    version: Version
    shared_read: str

    def as_dict(self):
        return {
            "mount": self.mount,
            "relative": self.relative,
            "path": self.path,
            "backend": self.object.backend,
            "object": self.object.token,
            "locator": self.object.locator,
            "version": self.version.token,
            "proven": self.object.same_object(self.version.object),
            "shared_read": self.shared_read,
        }


@dataclass(frozen=True)
class Read:
    """One real read and every mount that was served from it.

    ``observable`` says whether the read goes through the backend's public
    ``open`` (and is therefore counted by an open-request ledger); a direct
    read of an in-memory pinned object is a real read but not an open.
    """

    key: str
    backend: str
    object: str | None
    version: str | None
    mounts: tuple[str, ...]
    observable: bool = True


@dataclass
class ReadPlan:
    """One fact per mount and one real read per distinct object version."""

    facts: list[MountFact] = field(default_factory=list)
    reads: dict[str, list[str]] = field(default_factory=dict)
    observable_reads: set[str] = field(default_factory=set)

    def facts_for(self, mount_name):
        return [f for f in self.facts if f.mount == mount_name]

    def fact(self, mount_name, relative=None):
        candidates = self.facts_for(mount_name)
        if relative is not None:
            candidates = [
                f for f in candidates if f.relative == stringify_path(relative)
            ]
        if len(candidates) != 1:
            raise KeyError(
                f"mount {mount_name!r} has {len(candidates)} facts for "
                f"{relative!r}, expected exactly one"
            )
        return candidates[0]

    @property
    def read_count(self):
        return len(self.reads)

    def read_entries(self):
        """Every real read with the backend and object it reads."""
        out = []
        for key, names in self.reads.items():
            fact = _lookup_key(self, names[0], key)
            out.append(
                Read(
                    key=key,
                    backend=fact.object.backend,
                    object=fact.object.token if fact.object.resolved else None,
                    version=fact.version.token if fact.version.resolved else None,
                    mounts=tuple(names),
                    observable=key in self.observable_reads,
                )
            )
        return out

    def backend_read_count(self, backend):
        """Observable real reads that hit a given backend's ``open``."""
        return sum(
            1
            for read in self.read_entries()
            if read.backend == backend and read.observable
        )

    def receipt(self):
        """A serialisable statement of each mount's independent fact."""
        entries = self.read_entries()
        return {
            "mounts": [fact.as_dict() for fact in self.facts],
            "reads": {key: list(names) for key, names in self.reads.items()},
            "read_count": self.read_count,
            "observable_read_count": sum(1 for read in entries if read.observable),
            "backend_read_count": {
                backend: self.backend_read_count(backend)
                for backend in sorted({read.backend for read in entries})
            },
            "direct_read_count": sum(1 for read in entries if not read.observable),
        }


class _PinnedRead:
    """A real read performed once and replayed to every mount sharing it."""

    def __init__(self, fetch):
        self._fetch = fetch
        self._done = threading.Event()
        self._data = None
        self._error = None

    def data(self):
        if not self._done.is_set():
            try:
                self._data = self._fetch()
            except BaseException as e:  # noqa: BLE001 - replayed to callers
                self._error = e
            finally:
                self._done.set()
        if self._error is not None:
            raise self._error
        return self._data


def _resolve(mount, relative, pins):
    """Resolve every match of ``relative`` under ``mount``."""
    entries = []
    for path in mount.fs.glob(mount.full_path(relative)) if mount.fs else []:
        key = (mount.name, path)
        if pins and key in pins:
            version = pins[key]
            identity = version.object
        else:
            info = mount.fs.info(path)
            if info.get("type") != "file":
                continue
            identity = _object_identity(mount.fs, path, info)
            version = _object_version(mount.fs, path, identity, info)
        entries.append((path, identity, version))
    return entries


def _object_identity(fs, path, info):
    method = getattr(fs, "object_identity", None)
    if method is not None:
        try:
            identity = method(path, info=info)
        except (FileNotFoundError, NotImplementedError):
            pass
        else:
            if identity is not None:
                return identity
    # No identity proof: keep this mount's object separate from every other.
    return ObjectIdentity(f"{type(fs).__module__}.{type(fs).__name__}", None, path)


def _object_version(fs, path, identity, info):
    method = getattr(fs, "object_version", None)
    if method is not None:
        try:
            version = method(path, info=info)
        except (FileNotFoundError, NotImplementedError):
            pass
        else:
            if version is not None:
                if version.object is None:
                    version = Version(identity, version.token, version.detail)
                return version
    parts = [str(info.get(k)) for k in ("size", "mtime", "ino", "created")]
    if all(p == "None" for p in parts):
        token = None
    else:
        token = tokenize(type(fs).__name__, path, *parts)
    return Version(identity, token, _VersionPin(fs, path))


@dataclass(frozen=True)
class _VersionPin:
    """Read a path through the backend's public ``open``.

    Only used for backends that do not provide ``read_object`` or
    ``object_version``; it cannot survive the path changing after the plan
    was built.  It still goes through the backend's normal open, so a real
    open request is observable for counting.
    """

    fs: Any
    path: str

    def read(self):
        with self.fs.open(self.path, "rb") as f:
            return f.read()


def _is_observable(fs):
    """Whether a real read on this backend goes through a public ``open``."""
    if fs is None:
        return True
    return getattr(fs, "observable_reads", True)


def _read_key(identity, version, fact_index):
    if not identity.resolved:
        # Unresolved objects are unique per fact by construction.
        return tokenize("unresolved", fact_index, identity.locator)
    return tokenize(identity.backend, identity.token, version.token)


def plan_reads(mounts, relative="sales.csv", *, pins=None):
    """Resolve ``relative`` under every mount and build a read plan.

    Every call re-resolves each mount against the backend's current state,
    so the returned plan pins the version that is current now -- independently
    per mount.  Plans already built are immutable: their facts keep the
    objects and versions captured when they were built.

    Parameters
    ----------
    mounts: sequence of Mount
        Every mount appears independently in the plan, even mounts sharing an
        object with another mount.
    relative: str
        Mount-relative path or glob.  Resolution uses the filesystem's normal
        ``glob`` implementation.
    pins: Mapping, optional
        ``(mount name, path) -> Version`` to force particular versions.

    Returns
    -------
    ReadPlan
    """
    facts = []
    reads = {}
    observable = set()
    for mount in mounts:
        for path, identity, version in _resolve(mount, relative, pins):
            key = _read_key(identity, version, len(facts))
            facts.append(
                MountFact(
                    mount=mount.name,
                    relative=stringify_path(relative),
                    path=path,
                    object=identity,
                    version=version,
                    shared_read=key,
                )
            )
            reads.setdefault(key, []).append(mount.name)
            if _is_observable(mount.fs):
                observable.add(key)
    return ReadPlan(facts=facts, reads=reads, observable_reads=observable)


def _lookup_key(plan, mount_name, key):
    for fact in plan.facts:
        if fact.mount == mount_name and fact.shared_read == key:
            return fact
    raise KeyError(f"no fact for mount {mount_name!r} in read {key!r}")


def cache_plan(plan, cache):
    """Store every fact's object identity and pinned version in ``cache``.

    Useful for keeping a serialisable record of what an old plan resolved; it
    does not change what later ``plan_reads`` calls resolve.
    """
    for fact in plan.facts:
        cache[(fact.mount, fact.path)] = (fact.object, fact.version)
    return cache


def read_plan(plan, mounts, observer=None):
    """Perform one real read per distinct object version, replaying to mounts.

    Returns ``{mount name: bytes}``.  Mounts sharing an object version receive
    the same bytes from a single read.  Each mount's bytes come from the
    version pinned in ``plan``, never from whatever the backend currently
    names at the old path.

    ``observer``, if given, is called once per *real* read with a
    :class:`ReadEvent`; the number of events must equal
    ``plan.receipt()["read_count"]``.  Each event carries the mount whose
    fact supplied the read and the other mounts that replayed it.
    """
    by_name = {mount.name: mount for mount in mounts}
    out = {}
    for key, names in plan.reads.items():
        resolved = [
            (by_name[name], _lookup_key(plan, name, key))
            for name in names
            if name in by_name
        ]
        if not resolved:
            continue
        first = resolved[0][1]
        for mount, fact in resolved[1:]:
            if not fact.version.object.same_object(first.version.object):
                raise ValueError(
                    f"mount {mount.name!r} shares a read whose object differs"
                )
        if observer is not None:
            observer(
                ReadEvent(
                    key=key,
                    mount=resolved[0][0].name,
                    path=first.path,
                    object=first.object,
                    version=first.version,
                    replayed_to=[mount.name for mount, _ in resolved[1:]],
                    observable=key in plan.observable_reads,
                )
            )
        read = _PinnedRead(_fetch(*resolved[0]))
        for mount, _ in resolved:
            out[mount.name] = read.data()
    return out


@dataclass(frozen=True)
class ReadEvent:
    """One real read: which mount supplied it and who replayed it."""

    key: str
    mount: str
    path: str
    object: ObjectIdentity
    version: Version
    replayed_to: list[str] = field(default_factory=list)
    observable: bool = True


def _fetch(mount, fact):
    fs = mount.fs
    read_object = getattr(fs, "read_object", None) if fs is not None else None
    if read_object is not None:
        return lambda: read_object(fact.path, fact.version)
    pin = fact.version.detail
    if isinstance(pin, _VersionPin):
        return pin.read
    if fs is None:
        return lambda: _read_path(fact.path)
    return lambda: _read_path(fact.path)


def _read_path(path):
    with open(path, "rb") as f:
        return f.read()


def verify_receipt(plan, observed_reads):
    """Whether a receipt's declared read count matches observed reads.

    ``observed_reads`` is either an observable-open total (int) or a
    per-backend mapping such as ``{"local": 1}``, as an open-request ledger
    sees it.
    """
    receipt = plan.receipt()
    if isinstance(observed_reads, dict):
        observed = {str(k): v for k, v in observed_reads.items() if v}
        expected = {
            backend: count
            for backend, count in receipt["backend_read_count"].items()
            if count
        }
        return expected == observed
    return receipt["observable_read_count"] == observed_reads


def plan_identity_table(plan):
    """Mount -> object/version table, independent of relative names."""
    return {
        fact.mount: {
            "object": fact.object.token,
            "version": fact.version.token,
            "relative": fact.relative,
        }
        for fact in plan.facts
    }
