"""Registry of immutable vocabulary versions and batch factories."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from .batch import BatchSession
from .errors import VocabVersionNotFound
from .model import DEFAULT_SOURCE_PREFERENCE, Errata
from .snapshot import VocabSnapshot


@dataclass(slots=True)
class RegistryMetrics:
    """Observable vocabulary-processing volume for the whole registry."""

    versions_published: int = 0
    full_builds: int = 0
    errata_publishes: int = 0
    entries_in_full_builds: int = 0
    errata_entries_applied: int = 0
    batches_created: int = 0
    history_versions: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "versions_published": self.versions_published,
            "full_builds": self.full_builds,
            "errata_publishes": self.errata_publishes,
            "entries_in_full_builds": self.entries_in_full_builds,
            "errata_entries_applied": self.errata_entries_applied,
            "batches_created": self.batches_created,
            "history_versions": self.history_versions,
        }


class VocabRegistry:
    """Holds published immutable versions and creates version-pinned batches.

    Publication is atomic under a lock; snapshots themselves are immutable and
    safe to share across threads. Old batches keep strong references to their
    snapshot, so publishing errata never changes an in-flight or retained batch.
    """

    def __init__(
        self,
        *,
        normalizer: Any = None,
        default_preference: Sequence[str] = DEFAULT_SOURCE_PREFERENCE,
    ) -> None:
        self._normalizer = normalizer
        self._default_preference = tuple(default_preference)
        self._versions: dict[str, VocabSnapshot] = {}
        self._head_version_id: str | None = None
        self._lock = threading.RLock()
        self.metrics = RegistryMetrics()

    # ----------------------------------------------------------- publishing
    def publish(
        self,
        version_id: str,
        entries: Iterable[Any],
        edges: Iterable[Any] | None = None,
        *,
        set_head: bool = True,
        preference: Sequence[str] | None = None,
    ) -> VocabSnapshot:
        entries_list = list(entries)
        snapshot = VocabSnapshot.build(
            version_id,
            entries_list,
            edges,
            normalizer=self._normalizer,
            default_preference=preference or self._default_preference,
        )
        with self._lock:
            self._versions[version_id] = snapshot
            if set_head or self._head_version_id is None:
                self._head_version_id = version_id
            self.metrics.versions_published += 1
            self.metrics.full_builds += 1
            self.metrics.entries_in_full_builds += len(entries_list)
            self.metrics.history_versions = len(self._versions)
        return snapshot

    def publish_errata(
        self,
        version_id: str,
        changes: Errata | Iterable[Any] | None = None,
        *,
        base_version_id: str | None = None,
        errata: Errata | None = None,
        set_head: bool = True,
        preference: Sequence[str] | None = None,
    ) -> VocabSnapshot:
        """Publish a sparse correction derived from an existing version.

        ``changes`` may be an :class:`Errata` or an iterable of corrected entry
        mappings/``Term`` objects (the common "two errata items" case).
        """
        if errata is not None:
            patch = errata
        elif isinstance(changes, Errata):
            patch = changes
        elif changes is None:
            patch = Errata()
        else:
            patch = Errata(upsert_entries=tuple(changes))
        base_id = base_version_id or self._head_version_id
        if base_id is None:
            raise VocabVersionNotFound("<none>")
        base = self.get(base_id)
        snapshot = base.derive_errata(
            version_id,
            patch,
            default_preference=preference or self._default_preference,
        )
        with self._lock:
            self._versions[version_id] = snapshot
            if set_head:
                self._head_version_id = version_id
            self.metrics.versions_published += 1
            self.metrics.errata_publishes += 1
            self.metrics.errata_entries_applied += len(patch.upsert_entries)
            self.metrics.history_versions = len(self._versions)
        return snapshot

    # ------------------------------------------------------------- accessors
    def get(self, version_id: str) -> VocabSnapshot:
        with self._lock:
            snapshot = self._versions.get(version_id)
        if snapshot is None:
            raise VocabVersionNotFound(version_id)
        return snapshot

    def has_version(self, version_id: str) -> bool:
        with self._lock:
            return version_id in self._versions

    def head(self) -> VocabSnapshot:
        if self._head_version_id is None:
            raise VocabVersionNotFound("<none>")
        return self.get(self._head_version_id)

    @property
    def head_version_id(self) -> str | None:
        return self._head_version_id

    def version_ids(self) -> list[str]:
        with self._lock:
            return list(self._versions.keys())

    def create_batch(
        self,
        *,
        version_id: str | None = None,
        batch_id: str | None = None,
        source_preference: Sequence[str] | None = None,
        alias_field: Any = None,
        validators: Sequence[Any] = (),
        callbacks: Sequence[Any] = (),
        max_hops: int = 64,
    ) -> BatchSession:
        """Create a batch pinned to ``version_id`` (default: current head)."""
        snapshot = self.get(version_id) if version_id is not None else self.head()
        session = BatchSession(
            snapshot,
            batch_id=batch_id,
            source_preference=source_preference,
            alias_field=alias_field,
            validators=validators,
            callbacks=callbacks,
            max_hops=max_hops,
        )
        with self._lock:
            self.metrics.batches_created += 1
        return session

    def throughput_report(self) -> dict[str, Any]:
        with self._lock:
            return {
                "registry": self.metrics.as_dict(),
                "head_version": self._head_version_id,
                "versions": [
                    {
                        "version_id": vid,
                        "cache": snap.cache_info(),
                        "alias_keys": len(snap.all_alias_keys()),
                    }
                    for vid, snap in self._versions.items()
                ],
            }
