# Copyright 2026-present MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Synchronous PyMongo entry point for verified device identities.

This is the synchronous generation of the identity service, mirroring
:mod:`pymongo.asynchronous.identity`.  It pairs the storage-independent engine
in :mod:`bson.identity` with a
:class:`~pymongo.synchronous.collection.Collection` (or any duck-typed
collection providing ``find_one``, ``find`` and ``update_one``).

The service never re-encodes a verified identity: ordinary subtype ``0``
binaries stay plain :class:`bytes` and custom subtype ``128`` binaries stay
:class:`~bson.binary.Binary` with subtype ``128``, so readers from the older
driver generation and the legacy device table keep understanding the bytes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bson.identity import (
    DocumentMigrationOutcome,
    IdentityError,
    IdentityEvidence,
    IdentityLocation,
    IdentityMigrator,
    IdentityRegistry,
    IdentityResolution,
    IdentityResolver,
    IdentityVerificationError,
    MigrationReport,
    binary_parts,
    format_path,
    get_at_path,
    parse_path,
)

__all__ = [
    "DocumentMigrationOutcome",
    "IdentityError",
    "IdentityEvidence",
    "IdentityLocation",
    "IdentityMigrator",
    "IdentityRegistry",
    "IdentityResolution",
    "IdentityResolver",
    "IdentityService",
    "IdentityVerificationError",
    "MigrationReport",
]


class IdentityService:
    """Read, certify and migrate verified device identities synchronously.

    :param collection: A sync PyMongo collection (or compatible fake).
    :param registry: Optional pre-populated :class:`~bson.identity.IdentityRegistry`.
        A new empty registry is created when omitted.
    :param resolver: Optional custom :class:`~bson.identity.IdentityResolver`.
    :param rebase_registry: Update evidence locations when array slots move.
    :param repair_representation: Restore a certified subtype when the payload
        is unchanged but the representation drifted.
    """

    def __init__(
        self,
        collection: Any,
        registry: IdentityRegistry | None = None,
        resolver: IdentityResolver | None = None,
        *,
        rebase_registry: bool = True,
        repair_representation: bool = True,
    ) -> None:
        self.collection = collection
        self.registry = registry if registry is not None else IdentityRegistry()
        self.resolver = resolver if resolver is not None else IdentityResolver(self.registry)
        self.migrator = IdentityMigrator(
            self.registry,
            self.resolver,
            rebase_registry=rebase_registry,
            repair_representation=repair_representation,
        )
        self.collection_name: str | None = getattr(collection, "name", None)

    def get_document(self, document_id: Any) -> dict[str, Any] | None:
        """Fetch one document by its ``_id``."""
        return self.collection.find_one({"_id": document_id})

    def _location(self, document_id: Any, path: Any, version: Any) -> IdentityLocation:
        if isinstance(path, IdentityLocation):
            return path
        return IdentityLocation(
            collection=self.collection_name,
            document_id=document_id,
            path=parse_path(path),
            version=version,
        )

    def resolve(
        self,
        document_id: Any,
        path: Any,
        *,
        version: str | int | None = None,
    ) -> IdentityResolution:
        """Resolve the certified identity at ``path`` in document ``_id``."""
        doc = self.get_document(document_id)
        if doc is None:
            raise IdentityError(f"document {document_id!r} not found in {self.collection_name!r}")
        location = self._location(document_id, path, version)
        return self.resolver.resolve(doc, location, current_version=version)

    def read_identity(
        self,
        document_id: Any,
        path: Any,
        *,
        version: str | int | None = None,
    ) -> bytes:
        """Return the verified identity payload bytes.

        Raises :class:`~bson.identity.IdentityVerificationError` when the
        location is unverified, ambiguous or missing.
        """
        resolution = self.resolve(document_id, path, version=version)
        if not resolution.trusted or resolution.payload is None:
            raise IdentityVerificationError(
                f"cannot read verified identity at {resolution.location.dotted}: "
                f"{resolution.status.value} - {resolution.detail}"
            )
        return resolution.payload

    def certify(
        self,
        *,
        document_id: Any,
        path: Any,
        value: Any = None,
        source: str = "supplementary_evidence",
        identity_id: str | None = None,
        version: str | int | None = None,
        status: str = "certified",
        note: str | None = None,
    ) -> IdentityEvidence:
        """Certify the binary at ``path`` (or an explicit ``value``).

        The certified record stores the representation (subtype/length/digest)
        and the source so the position can be audited later.
        """
        if value is None:
            doc = self.get_document(document_id)
            if doc is None:
                raise IdentityError(
                    f"document {document_id!r} not found in {self.collection_name!r}"
                )
            found, value = get_at_path(doc, parse_path(path))
            if not found or binary_parts(value) is None:
                raise IdentityError(
                    f"no BSON binary at {format_path(parse_path(path))} in document {document_id!r}"
                )
        return self.registry.certify(
            value=value,
            document_id=document_id,
            path=path,
            collection=self.collection_name,
            version=version,
            identity_id=identity_id,
            source=source,
            status=status,
            note=note,
        )

    def check_location(
        self,
        document_id: Any,
        path: Any,
        *,
        version: str | int | None = None,
    ) -> dict[str, Any]:
        """Return the auditable verification result for a certified location."""
        resolution = self.resolve(document_id, path, version=version)
        return resolution.to_dict()

    def migrate_document(
        self,
        document_id: Any,
        *,
        version: str | int | None = None,
    ) -> DocumentMigrationOutcome:
        """Migrate one document: compute writes and apply them to the collection."""
        doc = self.get_document(document_id)
        if doc is None:
            raise IdentityError(f"document {document_id!r} not found in {self.collection_name!r}")
        outcome = self.migrator.migrate_document(
            doc,
            collection=self.collection_name,
            document_id=document_id,
            version=version,
            apply=False,
        )
        for write in outcome.writes:
            self.collection.update_one({"_id": write.document_id}, write.to_update())
        return outcome

    def migrate_collection(
        self,
        filter: Mapping[str, Any] | None = None,
        *,
        version: str | int | None = None,
        on_outcome: Any = None,
    ) -> MigrationReport:
        """Migrate every document matched by ``filter`` (default: all).

        Writes are issued through ``update_one``; the returned
        :class:`~bson.identity.MigrationReport` carries the scanned/migrated
        counters used by the scale and latency guarantees.
        """
        report = MigrationReport()
        cursor = self.collection.find(dict(filter) if filter is not None else {})
        for doc in cursor:
            document_id = doc.get("_id") if isinstance(doc, Mapping) else None
            outcome = self.migrator.migrate_document(
                doc,
                collection=self.collection_name,
                document_id=document_id,
                version=version,
                apply=False,
            )
            for write in outcome.writes:
                self.collection.update_one({"_id": write.document_id}, write.to_update())
            report.add(outcome)
            if on_outcome is not None:
                on_outcome(outcome)
        return report.finish()
