"""Persistence cache and business-row store abstractions.

The :class:`PersistenceCache` only remembers versions backed by a write
receipt, so it always reflects what is truly durable. Stores expose
idempotent, version-aware writes: recovery may add missing rows or move a
row to a newer correct version, but it never silently overwrites an
existing same-version row.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pymongo.recovery.model import (
    ConflictingVersionError,
    EventKey,
    IncomingEvent,
    PersistedVersion,
    utc_now,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import Any


class WriteOutcome(Enum):
    """Result of one idempotent store write."""

    APPLIED = "applied"
    ALREADY_PRESENT = "already_present"


@runtime_checkable
class BusinessStore(Protocol):
    """Version-aware storage of business rows."""

    def find_versions(self, keys: Iterable[EventKey]) -> dict[EventKey, PersistedVersion]:
        """Return the stored row for each key that exists."""
        ...

    def insert_if_absent(self, event: IncomingEvent) -> WriteOutcome:
        """Insert the row only when no row for the event exists."""
        ...

    def update_to_version(self, event: IncomingEvent, expected_version: int) -> WriteOutcome:
        """Update the row only while its stored version is ``expected_version``."""
        ...


class PersistenceCache:
    """Receipt-backed view of the versions known to be durable."""

    def __init__(self) -> None:
        self._versions: dict[str, dict[int, PersistedVersion]] = {}

    def remember(self, version: PersistedVersion) -> None:
        self._versions.setdefault(version.event_id, {})[version.version] = version

    def remember_event(self, event: IncomingEvent) -> PersistedVersion:
        version = PersistedVersion(
            event_id=event.event_id,
            version=event.version,
            payload=dict(event.payload),
            confirmed_at=utc_now(),
        )
        self.remember(version)
        return version

    def is_persisted(self, key: EventKey) -> bool:
        return key.version in self._versions.get(key.event_id, {})

    def get(self, key: EventKey) -> PersistedVersion | None:
        return self._versions.get(key.event_id, {}).get(key.version)

    def latest(self, event_id: str) -> PersistedVersion | None:
        versions = self._versions.get(event_id)
        if not versions:
            return None
        return versions[max(versions)]

    def all_versions(self) -> tuple[PersistedVersion, ...]:
        return tuple(
            version for versions in self._versions.values() for version in versions.values()
        )


class InMemoryBusinessStore:
    """Deterministic :class:`BusinessStore` implementation used for tests."""

    def __init__(self) -> None:
        self._rows: dict[str, PersistedVersion] = {}
        self.query_count = 0
        self.write_count = 0

    def find_versions(self, keys: Iterable[EventKey]) -> dict[EventKey, PersistedVersion]:
        key_list = list(keys)
        if key_list:
            self.query_count += 1
        return {
            key: self._rows[key.event_id]
            for key in key_list
            if key.event_id in self._rows and self._rows[key.event_id].version == key.version
        }

    def insert_if_absent(self, event: IncomingEvent) -> WriteOutcome:
        self.write_count += 1
        stored = self._rows.get(event.event_id)
        if stored is not None:
            self._check_same_version_conflict(event, stored)
            return WriteOutcome.ALREADY_PRESENT
        self._rows[event.event_id] = PersistedVersion(
            event.event_id, event.version, dict(event.payload), utc_now()
        )
        return WriteOutcome.APPLIED

    def update_to_version(self, event: IncomingEvent, expected_version: int) -> WriteOutcome:
        self.write_count += 1
        stored = self._rows.get(event.event_id)
        if stored is None:
            raise ConflictingVersionError(
                f"cannot advance {event.event_id} to v{event.version}: no row at "
                f"v{expected_version} to update"
            )
        self._check_same_version_conflict(event, stored)
        if stored.version != expected_version:
            return WriteOutcome.ALREADY_PRESENT
        self._rows[event.event_id] = PersistedVersion(
            event.event_id, event.version, dict(event.payload), utc_now()
        )
        return WriteOutcome.APPLIED

    @staticmethod
    def _check_same_version_conflict(event: IncomingEvent, stored: PersistedVersion) -> None:
        if stored.version == event.version and stored.payload != dict(event.payload):
            raise ConflictingVersionError(
                f"stored {event.event_id} v{event.version} differs from the re-sent payload"
            )

    def stored(self, event_id: str) -> PersistedVersion | None:
        return self._rows.get(event_id)


class MongoBusinessStore:
    """Adapter that runs the version-aware writes against a PyMongo collection.

    The collection stores one row per ``event_id`` carrying ``version`` and
    the event payload. All writes are conditional so concurrent actors
    cannot make the row move backwards or change a published version.
    """

    ID_FIELD = "event_id"
    VERSION_FIELD = "version"
    PAYLOAD_FIELD = "payload"

    def __init__(self, collection: Any) -> None:
        self._collection = collection
        self.query_count = 0
        self.write_count = 0

    def find_versions(self, keys: Iterable[EventKey]) -> dict[EventKey, PersistedVersion]:
        key_list = list(keys)
        if not key_list:
            return {}
        self.query_count += 1
        ids = {key.event_id for key in key_list}
        wanted = {(key.event_id, key.version) for key in key_list}
        cursor = self._collection.find(
            {self.ID_FIELD: {"$in": list(ids)}},
            {self.ID_FIELD: 1, self.VERSION_FIELD: 1, self.PAYLOAD_FIELD: 1},
        )
        found: dict[EventKey, PersistedVersion] = {}
        for doc in cursor:
            key = EventKey(doc[self.ID_FIELD], doc[self.VERSION_FIELD])
            if (key.event_id, key.version) in wanted:
                found[key] = PersistedVersion(
                    event_id=key.event_id,
                    version=key.version,
                    payload=dict(doc[self.PAYLOAD_FIELD]),
                    confirmed_at=utc_now(),
                )
        return found

    def insert_if_absent(self, event: IncomingEvent) -> WriteOutcome:
        self.write_count += 1
        result = self._collection.update_one(
            {self.ID_FIELD: event.event_id},
            {"$setOnInsert": self._doc(event)},
            upsert=True,
        )
        if result.upserted_id is not None:
            return WriteOutcome.APPLIED
        return self._classify_existing(event)

    def update_to_version(self, event: IncomingEvent, expected_version: int) -> WriteOutcome:
        self.write_count += 1
        result = self._collection.update_one(
            {self.ID_FIELD: event.event_id, self.VERSION_FIELD: expected_version},
            {"$set": self._doc(event)},
        )
        if result.modified_count:
            return WriteOutcome.APPLIED
        existing = self._collection.find_one(
            {self.ID_FIELD: event.event_id},
            {self.VERSION_FIELD: 1, self.PAYLOAD_FIELD: 1},
        )
        if existing is None:
            raise ConflictingVersionError(
                f"cannot advance {event.event_id} to v{event.version}: no row at "
                f"v{expected_version} to update"
            )
        return self._classify_existing_doc(event, existing)

    def _classify_existing(self, event: IncomingEvent) -> WriteOutcome:
        stored = self._collection.find_one(
            {self.ID_FIELD: event.event_id},
            {self.VERSION_FIELD: 1, self.PAYLOAD_FIELD: 1},
        )
        if stored is None:
            return WriteOutcome.ALREADY_PRESENT
        return self._classify_existing_doc(event, stored)

    def _classify_existing_doc(
        self, event: IncomingEvent, stored: Mapping[str, Any]
    ) -> WriteOutcome:
        if stored[self.VERSION_FIELD] == event.version and stored[self.PAYLOAD_FIELD] != dict(
            event.payload
        ):
            raise ConflictingVersionError(
                f"stored {event.event_id} v{event.version} differs from the re-sent payload"
            )
        return WriteOutcome.ALREADY_PRESENT

    def _doc(self, event: IncomingEvent) -> Mapping[str, Any]:
        return {
            self.ID_FIELD: event.event_id,
            self.VERSION_FIELD: event.version,
            self.PAYLOAD_FIELD: dict(event.payload),
        }
