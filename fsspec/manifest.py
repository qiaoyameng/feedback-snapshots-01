"""Compatible two-generation partition manifests on top of FSMap.

Each partition owns one FSMap root, so partitions are fully independent.
Within a partition the following keys are used:

``manifest``
    Legacy published key: a single JSON object mapping object name to
    object version, e.g. ``{"a": "v8", "b": "v2"}``. Old consumers read
    only this key. It stays the atomic publish point for both
    generations of clients.
``release``
    New-generation published key: a single JSON object
    ``{"versions": {...}, "entries": {...}}`` binding every published
    object version to its confirmed digest and source.
``pending/<name>``
    Staged per-object entries written while a migration is in progress.
    Readers never consult these keys, so a half-staged set is never
    treated as published.

Publishing order is ``pending/*`` -> ``release`` -> ``manifest`` (last).
A crash at any point leaves readers with either the complete previous
release or the complete new one.
"""

import hashlib
import json

LEGACY_KEY = "manifest"
RELEASE_KEY = "release"
PENDING_PREFIX = "pending/"

_MISSING = object()


class ManifestStore:
    """Read and publish partition manifests over an FSMap.

    Parameters
    ----------
    mapper: FSMap
        Mapping rooted at the partition's own directory.
    """

    def __init__(self, mapper):
        self.mapper = mapper

    @staticmethod
    def _dumps(obj):
        return json.dumps(obj, sort_keys=True).encode()

    @staticmethod
    def _loads(raw):
        return json.loads(raw.decode())

    def _read_json(self, key, default=_MISSING):
        try:
            return self._loads(self.mapper[key])
        except KeyError:
            if default is not _MISSING:
                return default
            raise

    # ---- old-generation interface (legacy key only) ----

    def read_versions(self):
        """Published ``{name: version}`` exactly as old consumers see it."""
        return self._read_json(LEGACY_KEY, default={})

    def write_versions(self, versions):
        """Legacy producer write; the only thing an old client ever does."""
        self.mapper[LEGACY_KEY] = self._dumps(dict(versions))

    # ---- digest bindings ----

    def bound_entries(self):
        """Entries bound by the currently published release, if any."""
        release = self._read_json(RELEASE_KEY, default=None)
        if not release:
            return {}
        return dict(release.get("entries", {}))

    @staticmethod
    def confirm_entry(name, version, resolver):
        """Confirm an entry from the object's actual content and source.

        Parameters
        ----------
        name, version: str
            Object to confirm.
        resolver: callable(name, version) -> (content: bytes, source: str)
            Supplies the object's real content and where it came from.
        """
        content, source = resolver(name, version)
        return {
            "version": version,
            "digest": hashlib.sha256(content).hexdigest(),
            "source": source,
        }

    # ---- new-generation consumer ----

    def read_release(self, resolver):
        """Published entries with confirmed digest and source per object.

        Published versions always come from the legacy ``manifest`` key.
        A binding from the published ``release`` key is reused when its
        version matches; anything else (e.g. a version written by an old
        producer after a rollback) is confirmed from the object's actual
        content and source. Pending keys are never consulted.
        """
        bound = self.bound_entries()
        entries = {}
        for name, version in self.read_versions().items():
            entry = bound.get(name)
            if entry is not None and entry.get("version") == version:
                entries[name] = {**entry, "origin": "bound"}
            else:
                entry = self.confirm_entry(name, version, resolver)
                entries[name] = {**entry, "origin": "confirmed"}
        return entries

    # ---- new-generation producer ----

    def stage(self, versions, resolver):
        """Write pending entries, reusing bindings already tied to a version.

        Returns the entries so they can be committed later. Nothing
        staged here is visible to readers until :meth:`commit` and the
        final legacy manifest write.
        """
        bound = self.bound_entries()
        entries = {}
        for name, version in versions.items():
            entry = bound.get(name)
            if entry is None or entry.get("version") != version:
                entry = self.confirm_entry(name, version, resolver)
            entries[name] = entry
            self.mapper[PENDING_PREFIX + name] = self._dumps(entry)
        return entries

    def commit(self, versions, entries):
        """Atomically publish the new-generation release key."""
        self.mapper[RELEASE_KEY] = self._dumps(
            {"versions": dict(versions), "entries": entries}
        )

    def publish(self, versions, resolver):
        """Full migration: stage, commit, then flip the legacy manifest."""
        entries = self.stage(versions, resolver)
        self.commit(versions, entries)
        self.write_versions(versions)
        return entries

    def cleanup(self):
        """Drop staged pending keys; safe any time after commit."""
        for key in list(self.mapper):
            if key.startswith(PENDING_PREFIX):
                del self.mapper[key]
