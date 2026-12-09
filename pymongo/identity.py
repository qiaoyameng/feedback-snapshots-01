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

"""Re-import of the synchronous device-identity API for compatibility.

The asynchronous entry point lives at
:mod:`pymongo.asynchronous.identity` (``AsyncIdentityService``); the pure
BSON-level engine lives at :mod:`bson.identity`.
"""

from __future__ import annotations

from bson.identity import (
    GENERIC_BINARY_SUBTYPE,
    KNOWN_IDENTITY_SUBTYPES,
    USER_DEFINED_BINARY_SUBTYPE,
    BinaryFingerprint,
    CertificationStatus,
    DocumentMigrationOutcome,
    EvidenceCheck,
    IdentityError,
    IdentityEvidence,
    IdentityLocation,
    IdentityManifestError,
    IdentityMigrator,
    IdentityRegistry,
    IdentityRepresentation,
    IdentityResolution,
    IdentityResolver,
    IdentityVerificationError,
    MigrationRebase,
    MigrationReport,
    MigrationStatus,
    MigrationWrite,
    ResolutionStatus,
    build_registry,
    canonical_binary,
    format_dot_path,
    format_path,
    get_at_path,
    iter_binary_values,
    legacy_read,
    migrate_documents,
    parse_path,
    set_at_path,
    verify_document,
)
from pymongo.asynchronous.identity import AsyncIdentityService
from pymongo.synchronous.identity import IdentityService

__doc__ = IdentityService.__doc__

__all__ = [
    "GENERIC_BINARY_SUBTYPE",
    "KNOWN_IDENTITY_SUBTYPES",
    "USER_DEFINED_BINARY_SUBTYPE",
    "AsyncIdentityService",
    "BinaryFingerprint",
    "CertificationStatus",
    "DocumentMigrationOutcome",
    "EvidenceCheck",
    "IdentityError",
    "IdentityEvidence",
    "IdentityLocation",
    "IdentityManifestError",
    "IdentityMigrator",
    "IdentityRegistry",
    "IdentityRepresentation",
    "IdentityResolution",
    "IdentityResolver",
    "IdentityService",
    "IdentityVerificationError",
    "MigrationRebase",
    "MigrationReport",
    "MigrationStatus",
    "MigrationWrite",
    "ResolutionStatus",
    "build_registry",
    "canonical_binary",
    "format_dot_path",
    "format_path",
    "get_at_path",
    "iter_binary_values",
    "legacy_read",
    "migrate_documents",
    "parse_path",
    "set_at_path",
    "verify_document",
]
