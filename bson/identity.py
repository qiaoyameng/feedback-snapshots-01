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

"""Verified device identity handling for BSON binary fields.

The device library stores legacy identities in two BSON binary
representations:

* ordinary BSON binary (subtype ``0``), which PyMongo decodes to plain
  :class:`bytes` and which must keep its original bytes untouched;
* a user-defined binary (subtype ``128``), decoded to
  :class:`~bson.binary.Binary` with ``subtype == 128``.

The same byte payload can also appear as a measurement in the same document,
so a value comparison alone can never prove that a binary is an identity.
Old position notes (``IdentityLocation``) are bound to a specific document
version and to the actual array slot of that version.  When array slots move,
a bare positional read can therefore hand back a measurement.

This module provides the storage-independent core used by both PyMongo entry
points (the synchronous :mod:`pymongo.identity` service and the asynchronous
:mod:`pymongo.asynchronous.identity` service):

* :class:`BinaryFingerprint` binds a binary value to its subtype, length and
  SHA-256 digest (the "representation at the time");
* :class:`IdentityEvidence` is a certified location plus that fingerprint and
  its source/provenance;
* :class:`IdentityRegistry` indexes evidence by position and by content;
* :class:`IdentityResolver` verifies recorded positions, relocates identities
  after slot moves and refuses ambiguous matches;
* :class:`IdentityMigrator` plans and applies idempotent,
  representation-preserving migrations and reports how many documents were
  actually written.

The core only operates on decoded BSON documents (mappings of
``dict``/``list``/``bytes``/``Binary``) and has no driver or network
dependency, which makes it usable with in-memory corpora, fakes and the real
PyMongo collections alike.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from bson.binary import BINARY_SUBTYPE, USER_DEFINED_SUBTYPE, Binary

__all__ = [
    "GENERIC_BINARY_SUBTYPE",
    "KNOWN_IDENTITY_SUBTYPES",
    "USER_DEFINED_BINARY_SUBTYPE",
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
    "IdentityVerificationError",
    "MigrationRebase",
    "MigrationReport",
    "MigrationStatus",
    "MigrationWrite",
    "PathElement",
    "ResolutionStatus",
    "binary_parts",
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

#: BSON binary subtype used for ordinary (generic) binary data.
GENERIC_BINARY_SUBTYPE: int = BINARY_SUBTYPE

#: Custom user-defined subtype used by the legacy device identity table.
USER_DEFINED_BINARY_SUBTYPE: int = USER_DEFINED_SUBTYPE

#: The two legacy identity representations this module can prove and preserve.
KNOWN_IDENTITY_SUBTYPES: tuple[int, ...] = (
    GENERIC_BINARY_SUBTYPE,
    USER_DEFINED_BINARY_SUBTYPE,
)

PathElement = str | int
PathLike = str | Sequence[PathElement]
Document = Mapping[str, Any]


class IdentityRepresentation(str, Enum):
    """The BSON binary representation of a legacy identity."""

    GENERIC = "generic"
    """Ordinary BSON binary, subtype ``0``; decoded as :class:`bytes`."""

    USER_DEFINED = "user_defined"
    """Custom user-defined binary, subtype ``128``."""

    UNKNOWN = "unknown"
    """Any other binary subtype."""

    @classmethod
    def from_subtype(cls, subtype: int) -> IdentityRepresentation:
        if subtype == GENERIC_BINARY_SUBTYPE:
            return cls.GENERIC
        if subtype == USER_DEFINED_BINARY_SUBTYPE:
            return cls.USER_DEFINED
        return cls.UNKNOWN


class CertificationStatus(str, Enum):
    """Lifecycle status of a piece of identity evidence."""

    CERTIFIED = "certified"
    """Verified by supplementary evidence."""

    APPROVED = "approved"
    """Approved by the legacy identity table / an approval workflow."""

    REVOKED = "revoked"
    """Evidence no longer valid; it must not drive migration."""


class ResolutionStatus(str, Enum):
    """Outcome of resolving an identity inside a document."""

    VERIFIED = "verified"
    """The recorded position still holds the certified representation."""

    RELOCATED = "relocated"
    """The slot moved; exactly one matching identity was found in the array."""

    REPRESENTATION_CHANGED = "representation_changed"
    """The payload matches but the BSON subtype/representation differs."""

    AMBIGUOUS = "ambiguous"
    """Several indistinguishable candidates exist (e.g. same-valued measurements)."""

    MISSING = "missing"
    """No matching binary could be found."""

    UNVERIFIED = "unverified"
    """No active evidence covers the requested location."""


class MigrationStatus(str, Enum):
    """Aggregate outcome status of one document migration."""

    MIGRATED = "migrated"
    ALREADY_CORRECT = "already_correct"
    REBASED = "rebased"
    AMBIGUOUS = "ambiguous"
    MISSING = "missing"
    UNVERIFIED = "unverified"
    UNTRACKED = "untracked"
    ERROR = "error"


class IdentityError(Exception):
    """Base class for identity handling errors."""


class IdentityVerificationError(IdentityError):
    """Raised when a verified identity cannot be read at a trusted location."""


class IdentityManifestError(IdentityError):
    """Raised when a legacy location manifest cannot be parsed."""


# ---------------------------------------------------------------------------
# Binary / path helpers
# ---------------------------------------------------------------------------


def binary_parts(value: Any) -> tuple[bytes, int] | None:
    """Return ``(payload, subtype)`` for a BSON binary value.

    Plain :class:`bytes` and bytes-like values are treated as subtype ``0``,
    matching PyMongo's decoding of generic BSON binary.  Returns ``None`` for
    non-binary values.
    """
    if isinstance(value, Binary):
        return bytes(value), value.subtype
    if isinstance(value, bytes):
        return value, GENERIC_BINARY_SUBTYPE
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value), GENERIC_BINARY_SUBTYPE
    return None


def canonical_binary(payload: bytes, subtype: int) -> bytes | Binary:
    """Build the canonical in-memory BSON value for ``payload``/``subtype``.

    Subtype ``0`` is returned as plain :class:`bytes` (the form PyMongo decodes
    generic binary to), so the original bytes are preserved verbatim.  Every
    other subtype (notably ``128``) is wrapped in :class:`Binary` so encoding
    keeps the custom subtype.
    """
    if subtype == GENERIC_BINARY_SUBTYPE:
        return bytes(payload)
    return Binary(bytes(payload), subtype)


_BRACKET_INDEX_RE = re.compile(r"^\[(\d+)\]$")


def parse_path(path: PathLike) -> tuple[PathElement, ...]:
    """Parse a location path into a tuple of field names and array indices.

    Accepted forms::

        "device_id"                 -> ("device_id",)
        "devices.2.identity"         -> ("devices", 2, "identity")
        "devices[2].identity"      -> ("devices", 2, "identity")
        "devices[2][0]"             -> ("devices", 2, 0)
        ["devices", 2, "identity"]   -> ("devices", 2, "identity")

    Numeric string tokens are converted to ``int`` indices.
    """
    if isinstance(path, str):
        text = path.strip()
        if not text:
            raise IdentityManifestError("identity location path must not be empty")
        tokens = re.findall(r"\[\d+\]|[^.\[\]]+", text)
        if not tokens:
            raise IdentityManifestError(f"could not parse identity location path: {path!r}")
        elements: list[PathElement] = []
        for token in tokens:
            bracket_match = _BRACKET_INDEX_RE.match(token)
            if bracket_match:
                elements.append(int(bracket_match.group(1)))
            elif token.isdigit():
                elements.append(int(token))
            else:
                elements.append(token.strip())
        return tuple(elements)
    if isinstance(path, (list, tuple)):
        parsed: list[PathElement] = []
        for element in path:
            if isinstance(element, bool):
                raise IdentityManifestError(f"invalid path element: {element!r}")
            if isinstance(element, int):
                if element < 0:
                    raise IdentityManifestError(f"array index must be non-negative: {element}")
                parsed.append(element)
            elif isinstance(element, str):
                if element.isdigit():
                    parsed.append(int(element))
                else:
                    parsed.append(element)
            else:
                raise IdentityManifestError(f"invalid path element: {element!r}")
        if not parsed:
            raise IdentityManifestError("identity location path must not be empty")
        return tuple(parsed)
    raise IdentityManifestError(f"unsupported path type: {type(path)!r}")


def format_path(path: Sequence[PathElement]) -> str:
    """Render a parsed path as a dotted/bracket string for display."""
    parts: list[str] = []
    for index, element in enumerate(path):
        if isinstance(element, int):
            parts.append(f"[{element}]")
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", element):
            if index == 0:
                parts.append(element)
            else:
                parts.append(f".{element}")
        else:
            parts.append(f"[{json.dumps(element)}]")
    return "".join(parts)


def format_dot_path(path: Sequence[PathElement]) -> str:
    """Render a parsed path as a MongoDB update field path (``devices.0.id``).

    Array indices are rendered as numeric dot segments, which is the form
    accepted by ``$set`` and other update operators.
    """
    return ".".join(str(element) for element in path)


def get_at_path(doc: Any, path: Sequence[PathElement]) -> tuple[bool, Any]:
    """Navigate ``path`` in ``doc``.

    Returns ``(found, value)``.  Missing keys, out-of-range indices and
    non-container intermediates yield ``(False, None)`` instead of raising.
    """
    current = doc
    for element in path:
        if isinstance(element, int):
            if isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
                if 0 <= element < len(current):
                    current = current[element]
                    continue
            return False, None
        if isinstance(current, Mapping):
            if element in current:
                current = current[element]
                continue
            return False, None
        return False, None
    return True, current


def set_at_path(doc: Any, path: Sequence[PathElement], value: Any) -> None:
    """Set ``value`` at ``path`` in an in-memory document.

    Existing containers are traversed; missing mapping levels are created as
    dicts.  Array indices must already exist (migration only writes at
    locations that were resolved in the document).
    """
    if not path:
        raise IdentityManifestError("cannot set at empty path")
    current = doc
    for element in path[:-1]:
        if isinstance(element, int):
            if not isinstance(current, list):
                raise IdentityError(f"cannot descend into non-array at path {format_path(path)}")
            while len(current) <= element:
                current.append(None)
            current = current[element]
        elif isinstance(current, Mapping):
            if element not in current or current[element] is None:
                current[element] = {}
            current = current[element]
        else:
            raise IdentityError(f"cannot descend into non-mapping at path {format_path(path)}")
    last = path[-1]
    if isinstance(last, int):
        if not isinstance(current, list):
            raise IdentityError(f"cannot index non-array at path {format_path(path)}")
        while len(current) <= last:
            current.append(None)
        current[last] = value
    elif isinstance(current, Mapping):
        current[last] = value
    else:
        raise IdentityError(f"cannot set field {last!r} on {type(current)!r}")


def iter_binary_values(
    doc: Any, prefix: Sequence[PathElement] = ()
) -> Iterator[tuple[tuple[PathElement, ...], Any]]:
    """Yield ``(path, value)`` for every BSON binary value in ``doc``."""
    parts = binary_parts(doc)
    if parts is not None and prefix:
        yield tuple(prefix), doc
        return
    if isinstance(doc, Mapping):
        for key, value in doc.items():
            if isinstance(key, str):
                yield from iter_binary_values(value, (*prefix, key))
    elif isinstance(doc, Sequence) and not isinstance(doc, (str, bytes)):
        for index, value in enumerate(doc):
            yield from iter_binary_values(value, (*prefix, index))


def legacy_read(doc: Any, path: PathLike) -> Any:
    """Read a location using the legacy positional strategy.

    This returns whatever is at ``path`` without provenance or content
    verification; it is the "old entry" behaviour used as the latency
    baseline and may return a measurement after a slot move.
    """
    found, value = get_at_path(doc, parse_path(path))
    return value if found else None


# ---------------------------------------------------------------------------
# Fingerprints and locations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BinaryFingerprint:
    """Content + representation fingerprint of a BSON binary value."""

    subtype: int
    length: int
    digest: bytes

    @classmethod
    def of(cls, value: Any) -> BinaryFingerprint:
        parts = binary_parts(value)
        if parts is None:
            raise TypeError(f"expected a BSON binary value, got {type(value).__name__}")
        payload, subtype = parts
        return cls(subtype=subtype, length=len(payload), digest=hashlib.sha256(payload).digest())

    @property
    def hex_digest(self) -> str:
        return self.digest.hex()

    def matches_parts(self, payload: bytes, subtype: int) -> bool:
        return (
            subtype == self.subtype
            and len(payload) == self.length
            and hashlib.sha256(payload).digest() == self.digest
        )

    def matches(self, value: Any) -> bool:
        parts = binary_parts(value)
        if parts is None:
            return False
        payload, subtype = parts
        return self.matches_parts(payload, subtype)

    def same_payload(self, value: Any) -> bool:
        parts = binary_parts(value)
        if parts is None:
            return False
        payload, _subtype = parts
        return len(payload) == self.length and hashlib.sha256(payload).digest() == self.digest

    def to_dict(self) -> dict[str, Any]:
        return {
            "subtype": self.subtype,
            "representation": IdentityRepresentation.from_subtype(self.subtype).value,
            "length": self.length,
            "sha256": self.hex_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BinaryFingerprint:
        digest_hex = data.get("sha256") or data.get("digest") or data.get("checksum")
        if not isinstance(digest_hex, str):
            raise IdentityManifestError("fingerprint record is missing a sha256 digest")
        subtype = int(data.get("subtype", GENERIC_BINARY_SUBTYPE))
        length = int(data.get("length", 0))
        return cls(subtype=subtype, length=length, digest=bytes.fromhex(digest_hex))


@dataclass(frozen=True)
class IdentityLocation:
    """A provenance coordinate for an identity inside one document version.

    :param collection: collection name (``None`` when the corpus is unnamed).
    :param document_id: the document ``_id`` value.
    :param path: field path with integer array slots, e.g.
        ``("devices", 2, "identity")``.
    :param version: the document version/revision the position was recorded for.
    """

    collection: str | None
    document_id: Any
    path: tuple[PathElement, ...]
    version: str | int | None = None

    def __post_init__(self) -> None:
        if not self.path:
            raise IdentityManifestError("identity location requires a path")

    @property
    def dotted(self) -> str:
        return format_path(self.path)

    def position_key(self) -> str:
        """Stable key for the physical position (independent of version)."""
        return (
            f"{self.collection or ''}\x1f{_stable_identifier(self.document_id)}"
            f"\x1f{format_path(self.path)}"
        )

    def key(self) -> str:
        """Key including the recorded document version."""
        return f"{self.position_key()}\x1f{self.version!r}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "collection": self.collection,
            "document_id": self.document_id,
            "path": list(self.path),
            "dotted_path": self.dotted,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IdentityLocation:
        path = (
            data.get("path") or data.get("location") or data.get("field") or data.get("dotted_path")
        )
        if path is None:
            raise IdentityManifestError("location record is missing a path")
        document_id = data.get("document_id", data.get("_id", data.get("doc_id", data.get("id"))))
        return cls(
            collection=data.get("collection", data.get("coll")),
            document_id=document_id,
            path=parse_path(path),
            version=data.get("version", data.get("doc_version", data.get("revision"))),
        )


def _stable_identifier(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)) or value is None:
        return repr(value)
    # ObjectId, UUID and other BSON scalar types expose a stable repr.
    return repr(value)


@dataclass
class EvidenceCheck:
    """Result of checking a current binary against certified evidence."""

    present: bool = False
    is_binary: bool = False
    expected_subtype: int | None = None
    actual_subtype: int | None = None
    digest_match: bool = False
    subtype_match: bool = False
    bytes_match: bool = False
    version_expected: str | int | None = None
    version_actual: str | int | None = None
    version_match: bool = True
    source: str | None = None
    detail: str = ""

    @property
    def representation_ok(self) -> bool:
        return self.digest_match and self.subtype_match

    @property
    def ok(self) -> bool:
        return self.present and self.is_binary and self.representation_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "is_binary": self.is_binary,
            "expected_subtype": self.expected_subtype,
            "actual_subtype": self.actual_subtype,
            "digest_match": self.digest_match,
            "subtype_match": self.subtype_match,
            "bytes_match": self.bytes_match,
            "representation_ok": self.representation_ok,
            "version_expected": self.version_expected,
            "version_actual": self.version_actual,
            "version_match": self.version_match,
            "source": self.source,
            "ok": self.ok,
            "detail": self.detail,
        }


@dataclass
class IdentityEvidence:
    """A certified identity location with its representation and source.

    The fingerprint records the representation *at the time of certification*
    (subtype, length and digest), so a later reader can verify both the bytes
    and the encoding that the old material attested.
    """

    location: IdentityLocation
    fingerprint: BinaryFingerprint
    identity_id: str | None = None
    source: str = "legacy_manifest"
    status: str = CertificationStatus.CERTIFIED.value
    certified_version: str | int | None = None
    recorded_at: str | None = None
    note: str | None = None
    payload: bytes | None = None
    """Certified payload retained in memory for fast exact reads.

    Manifest-loaded evidence usually carries only the fingerprint digest;
    evidence created via :meth:`IdentityRegistry.certify` retains the exact
    bytes so the hot read path can compare in C instead of re-hashing.  The
    fingerprint remains the authoritative provenance record.
    """

    def __post_init__(self) -> None:
        if self.certified_version is None and self.location.version is not None:
            self.certified_version = self.location.version

    @property
    def active(self) -> bool:
        return self.status != CertificationStatus.REVOKED.value

    @property
    def position_key(self) -> str:
        return self.location.position_key()

    def check(self, value: Any, *, current_version: str | int | None = None) -> EvidenceCheck:
        parts = binary_parts(value)
        check = EvidenceCheck(
            expected_subtype=self.fingerprint.subtype,
            source=self.source,
            version_expected=self.certified_version,
            version_actual=current_version,
        )
        if current_version is not None and self.certified_version is not None:
            check.version_match = current_version == self.certified_version
        if parts is None:
            check.present = value is not None
            check.detail = "location does not contain BSON binary data"
            return check
        payload, subtype = parts
        check.present = True
        check.is_binary = True
        check.actual_subtype = subtype
        check.subtype_match = subtype == self.fingerprint.subtype
        check.bytes_match = (
            len(payload) == self.fingerprint.length
            and hashlib.sha256(payload).digest() == self.fingerprint.digest
        )
        check.digest_match = check.bytes_match
        if not check.subtype_match and check.bytes_match:
            check.detail = (
                f"payload matches but subtype changed from {self.fingerprint.subtype} to {subtype}"
            )
        elif not check.bytes_match:
            check.detail = "binary bytes do not match the certified fingerprint"
        else:
            check.detail = "certified representation and source verified"
        return check

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity_id": self.identity_id,
            "source": self.source,
            "status": self.status,
            "certified_version": self.certified_version,
            "recorded_at": self.recorded_at,
            "note": self.note,
            "payload_hex": self.payload.hex() if self.payload is not None else None,
            "location": self.location.to_dict(),
            "fingerprint": self.fingerprint.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IdentityEvidence:
        location_data = data.get("location")
        if location_data is None:
            location_data = data
        location = IdentityLocation.from_dict(location_data)
        fingerprint_data = data.get("fingerprint")
        if fingerprint_data is None:
            fingerprint_data = data
        fingerprint = BinaryFingerprint.from_dict(fingerprint_data)
        return cls(
            location=location,
            fingerprint=fingerprint,
            identity_id=data.get("identity_id", data.get("id")),
            source=data.get("source", "legacy_manifest"),
            status=data.get("status", CertificationStatus.CERTIFIED.value),
            certified_version=data.get("certified_version", location.version),
            recorded_at=data.get("recorded_at"),
            note=data.get("note"),
            payload=(
                bytes.fromhex(data["payload_hex"])
                if isinstance(data.get("payload_hex"), str)
                else None
            ),
        )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class IdentityRegistry:
    """In-memory, serializable index of certified identity evidence."""

    def __init__(self, evidences: Iterable[IdentityEvidence] | None = None) -> None:
        self._lock = threading.RLock()
        self._by_position: dict[str, IdentityEvidence] = {}
        self._by_digest: dict[str, list[IdentityEvidence]] = {}
        self._by_document: dict[tuple[str | None, str], list[IdentityEvidence]] = {}
        self._by_document_id: dict[str, list[IdentityEvidence]] = {}
        if evidences is not None:
            for evidence in evidences:
                self.add(evidence)

    def add(self, evidence: IdentityEvidence) -> IdentityEvidence:
        with self._lock:
            key = evidence.position_key
            self._by_position[key] = evidence
            digest_key = evidence.fingerprint.hex_digest
            bucket = self._by_digest.setdefault(digest_key, [])
            if not any(existing is evidence for existing in bucket):
                bucket.append(evidence)
            document_key = (
                evidence.location.collection,
                _stable_identifier(evidence.location.document_id),
            )
            doc_bucket = self._by_document.setdefault(document_key, [])
            if not any(existing is evidence for existing in doc_bucket):
                doc_bucket.append(evidence)
            document_id_key = _stable_identifier(evidence.location.document_id)
            id_bucket = self._by_document_id.setdefault(document_id_key, [])
            if not any(existing is evidence for existing in id_bucket):
                id_bucket.append(evidence)
            return evidence

    def certify(
        self,
        *,
        value: Any,
        document_id: Any,
        path: PathLike,
        collection: str | None = None,
        version: str | int | None = None,
        identity_id: str | None = None,
        source: str = "supplementary_evidence",
        status: str | CertificationStatus = CertificationStatus.CERTIFIED,
        recorded_at: str | None = None,
        note: str | None = None,
    ) -> IdentityEvidence:
        """Create and register evidence from a concrete binary ``value``."""
        fingerprint = BinaryFingerprint.of(value)
        parts = binary_parts(value)
        payload = parts[0] if parts is not None else None
        location = IdentityLocation(
            collection=collection,
            document_id=document_id,
            path=parse_path(path),
            version=version,
        )
        evidence = IdentityEvidence(
            location=location,
            fingerprint=fingerprint,
            identity_id=identity_id,
            source=source,
            status=status.value if isinstance(status, CertificationStatus) else str(status),
            certified_version=version,
            recorded_at=recorded_at,
            note=note,
            payload=payload,
        )
        return self.add(evidence)

    def get(self, location: IdentityLocation | str) -> IdentityEvidence | None:
        key = location.position_key() if isinstance(location, IdentityLocation) else location
        with self._lock:
            return self._by_position.get(key)

    def get_by_key(self, position_key: str) -> IdentityEvidence | None:
        with self._lock:
            return self._by_position.get(position_key)

    def for_document(
        self, document_id: Any, collection: str | None = None
    ) -> list[IdentityEvidence]:
        doc_key = (collection, _stable_identifier(document_id))
        with self._lock:
            return list(self._by_document.get(doc_key, ()))

    def for_document_id(self, document_id: Any) -> list[IdentityEvidence]:
        """Return all evidence for ``document_id`` regardless of collection.

        This is a fallback for registries assembled from legacy manifests that
        omit the collection name or for duck-typed test collections whose
        ``name`` differs from the manifest label.  The lookup is O(1) so the
        migration loop stays linear over the corpus.
        """
        with self._lock:
            return list(self._by_document_id.get(_stable_identifier(document_id), ()))

    def find_by_fingerprint(
        self, fingerprint: BinaryFingerprint | str, *, subtype: int | None = None
    ) -> list[IdentityEvidence]:
        digest_hex = (
            fingerprint.hex_digest if isinstance(fingerprint, BinaryFingerprint) else fingerprint
        )
        with self._lock:
            matches = list(self._by_digest.get(digest_hex, ()))
        if subtype is not None:
            matches = [item for item in matches if item.fingerprint.subtype == subtype]
        return matches

    def rebase(self, evidence: IdentityEvidence, new_path: PathLike) -> IdentityEvidence:
        """Move an evidence record to a relocated current position."""
        with self._lock:
            old_key = evidence.position_key
            parsed = parse_path(new_path)
            rebased = IdentityEvidence(
                location=IdentityLocation(
                    collection=evidence.location.collection,
                    document_id=evidence.location.document_id,
                    path=parsed,
                    version=evidence.location.version,
                ),
                fingerprint=evidence.fingerprint,
                identity_id=evidence.identity_id,
                source=evidence.source,
                status=evidence.status,
                certified_version=evidence.certified_version,
                recorded_at=evidence.recorded_at,
                note=evidence.note,
            )
            self._by_position.pop(old_key, None)
            digest_key = evidence.fingerprint.hex_digest
            digest_bucket = self._by_digest.get(digest_key)
            if digest_bucket is not None:
                self._by_digest[digest_key] = [
                    existing for existing in digest_bucket if existing is not evidence
                ]
                if not self._by_digest[digest_key]:
                    del self._by_digest[digest_key]
            doc_key = (
                evidence.location.collection,
                _stable_identifier(evidence.location.document_id),
            )
            doc_bucket = self._by_document.get(doc_key)
            if doc_bucket is not None:
                self._by_document[doc_key] = [
                    existing for existing in doc_bucket if existing is not evidence
                ]
                if not self._by_document[doc_key]:
                    del self._by_document[doc_key]
            document_id_key = _stable_identifier(evidence.location.document_id)
            id_bucket = self._by_document_id.get(document_id_key)
            if id_bucket is not None:
                self._by_document_id[document_id_key] = [
                    existing for existing in id_bucket if existing is not evidence
                ]
                if not self._by_document_id[document_id_key]:
                    del self._by_document_id[document_id_key]
            self.add(rebased)
            return rebased

    def revoke(self, location: IdentityLocation | str) -> bool:
        key = location.position_key() if isinstance(location, IdentityLocation) else location
        with self._lock:
            evidence = self._by_position.get(key)
            if evidence is None:
                return False
            evidence.status = CertificationStatus.REVOKED.value
            return True

    def all(self) -> list[IdentityEvidence]:
        with self._lock:
            return list(self._by_position.values())

    def active(self) -> list[IdentityEvidence]:
        return [evidence for evidence in self.all() if evidence.active]

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_position)

    def __iter__(self) -> Iterator[IdentityEvidence]:
        return iter(self.all())

    def to_dicts(self) -> list[dict[str, Any]]:
        return [evidence.to_dict() for evidence in self.all()]

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps({"version": 1, "evidences": self.to_dicts()}, indent=indent, default=str)

    def dumps(self) -> str:
        return self.to_json(indent=None)

    @classmethod
    def from_dicts(cls, records: Iterable[Mapping[str, Any]]) -> IdentityRegistry:
        registry = cls()
        for record in records:
            registry.add(IdentityEvidence.from_dict(record))
        return registry

    @classmethod
    def from_json(cls, text: str) -> IdentityRegistry:
        payload = json.loads(text)
        if isinstance(payload, Mapping) and "evidences" in payload:
            records = payload["evidences"]
        elif isinstance(payload, list):
            records = payload
        else:
            raise IdentityManifestError("unrecognized identity registry JSON document")
        return cls.from_dicts(records)

    @classmethod
    def from_manifest(cls, manifest: Any) -> IdentityRegistry:
        """Load evidence from an old location manifest.

        Accepts a list of record mappings, a mapping with an
        ``evidences``/``identities``/``records``/``certifications`` list, or a
        JSON string of either.  Record field names follow the
        :class:`IdentityEvidence` schema and common legacy aliases.
        """
        if isinstance(manifest, str):
            try:
                manifest = json.loads(manifest)
            except json.JSONDecodeError as exc:
                raise IdentityManifestError(f"manifest is not valid JSON: {exc}") from exc
        if isinstance(manifest, IdentityRegistry):
            return manifest
        if isinstance(manifest, list):
            records = manifest
        elif isinstance(manifest, Mapping):
            for key in ("evidences", "identities", "records", "certifications", "locations"):
                if key in manifest and isinstance(manifest[key], list):
                    records = manifest[key]
                    break
            else:
                records = [manifest]
        else:
            raise IdentityManifestError(f"unsupported manifest type: {type(manifest)!r}")
        return cls.from_dicts(records)


def build_registry(manifest: Any) -> IdentityRegistry:
    """Functional shortcut for :meth:`IdentityRegistry.from_manifest`."""
    return IdentityRegistry.from_manifest(manifest)


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


@dataclass
class IdentityResolution:
    """The resolved identity for one certified location in one document."""

    status: ResolutionStatus
    location: IdentityLocation
    evidence: IdentityEvidence | None = None
    current_path: tuple[PathElement, ...] | None = None
    value: Any = None
    payload: bytes | None = None
    subtype: int | None = None
    candidates: list[tuple[PathElement, ...]] = field(default_factory=list)
    representation_candidates: list[tuple[PathElement, ...]] = field(default_factory=list)
    check: EvidenceCheck | None = None
    detail: str = ""

    @property
    def trusted(self) -> bool:
        """True only for exact, provenance-backed resolutions."""
        return self.status in (ResolutionStatus.VERIFIED, ResolutionStatus.RELOCATED)

    @property
    def recoverable(self) -> bool:
        return self.status == ResolutionStatus.REPRESENTATION_CHANGED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value
            if isinstance(self.status, ResolutionStatus)
            else str(self.status),
            "location": self.location.to_dict(),
            "current_path": list(self.current_path) if self.current_path is not None else None,
            "payload_hex": self.payload.hex() if self.payload is not None else None,
            "subtype": self.subtype,
            "identity_id": self.evidence.identity_id if self.evidence else None,
            "source": self.evidence.source if self.evidence else None,
            "candidates": [format_path(path) for path in self.candidates],
            "representation_candidates": [
                format_path(path) for path in self.representation_candidates
            ],
            "check": self.check.to_dict() if self.check is not None else None,
            "detail": self.detail,
            "trusted": self.trusted,
        }


class IdentityResolver:
    """Resolve certified identity locations against decoded documents."""

    def __init__(
        self,
        registry: IdentityRegistry | None = None,
        *,
        relocate: bool = True,
        search_within_array: bool = True,
    ) -> None:
        self.registry = registry if registry is not None else IdentityRegistry()
        self.relocate = relocate
        self.search_within_array = search_within_array

    def resolve(
        self,
        doc: Mapping[str, Any],
        target: IdentityEvidence | IdentityLocation,
        *,
        current_version: str | int | None = None,
    ) -> IdentityResolution:
        if isinstance(target, IdentityEvidence):
            evidence = target
            location = evidence.location
        else:
            location = target
            evidence = self.registry.get(location)
            if evidence is None:
                return IdentityResolution(
                    status=ResolutionStatus.UNVERIFIED,
                    location=location,
                    detail="no active evidence registered for this location",
                )
        if not evidence.active:
            return IdentityResolution(
                status=ResolutionStatus.UNVERIFIED,
                location=location,
                evidence=evidence,
                detail=f"evidence source {evidence.source!r} is revoked",
            )

        recorded_path = location.path
        found, current_value = get_at_path(doc, recorded_path)
        check = (
            evidence.check(current_value, current_version=current_version)
            if found
            else EvidenceCheck(
                expected_subtype=evidence.fingerprint.subtype,
                source=evidence.source,
                version_expected=evidence.certified_version,
                version_actual=current_version,
                detail="recorded position is absent in the current document",
            )
        )

        if found and check.ok:
            payload, subtype = binary_parts(current_value)  # type: ignore[misc]
            return IdentityResolution(
                status=ResolutionStatus.VERIFIED,
                location=location,
                evidence=evidence,
                current_path=recorded_path,
                value=current_value,
                payload=payload,
                subtype=subtype,
                check=check,
                detail="certified position unchanged",
            )

        # The certified position still holds the same payload but in a
        # different BSON representation (for example a fallback writer stored
        # subtype 0 instead of the certified subtype 128).  The position is
        # still proven; only the encoding drifted, so report it directly and
        # let the migrator restore the certified representation.  Same-valued
        # binaries elsewhere in the document must not become competing answers.
        if found and check.bytes_match and not check.subtype_match:
            payload, subtype = binary_parts(current_value)  # type: ignore[misc]
            return IdentityResolution(
                status=ResolutionStatus.REPRESENTATION_CHANGED,
                location=location,
                evidence=evidence,
                current_path=recorded_path,
                value=current_value,
                payload=payload,
                subtype=subtype,
                representation_candidates=[recorded_path],
                check=check,
                detail=check.detail
                or "certified position holds the same payload in another representation",
            )

        if not self.relocate:
            return self._unresolved(evidence, location, check, current_value)

        exact_candidates, representation_candidates = self._search(
            doc, recorded_path, evidence.fingerprint
        )
        exact_candidates = [path for path in exact_candidates if path != recorded_path]
        representation_candidates = [
            path for path in representation_candidates if path != recorded_path
        ]

        if len(exact_candidates) == 1:
            candidate_path = exact_candidates[0]
            _found, candidate_value = get_at_path(doc, candidate_path)
            payload, subtype = binary_parts(candidate_value)  # type: ignore[misc]
            return IdentityResolution(
                status=ResolutionStatus.RELOCATED,
                location=location,
                evidence=evidence,
                current_path=candidate_path,
                value=candidate_value,
                payload=payload,
                subtype=subtype,
                candidates=exact_candidates,
                check=EvidenceCheck(
                    present=True,
                    is_binary=True,
                    expected_subtype=evidence.fingerprint.subtype,
                    actual_subtype=subtype,
                    digest_match=True,
                    subtype_match=True,
                    bytes_match=True,
                    source=evidence.source,
                    detail=(
                        f"identity moved from {format_path(recorded_path)} to "
                        f"{format_path(candidate_path)}"
                    ),
                ),
                detail=(
                    f"array slot moved: {format_path(recorded_path)} -> "
                    f"{format_path(candidate_path)}"
                ),
            )

        if len(exact_candidates) > 1:
            return IdentityResolution(
                status=ResolutionStatus.AMBIGUOUS,
                location=location,
                evidence=evidence,
                candidates=exact_candidates,
                check=check,
                detail=(
                    f"{len(exact_candidates)} positions hold the certified bytes; "
                    "value alone cannot distinguish the identity from same-valued measurements"
                ),
            )

        if len(representation_candidates) == 1:
            candidate_path = representation_candidates[0]
            _found, candidate_value = get_at_path(doc, candidate_path)
            parts = binary_parts(candidate_value)
            payload, subtype = parts if parts is not None else (None, None)  # type: ignore[assignment]
            return IdentityResolution(
                status=ResolutionStatus.REPRESENTATION_CHANGED,
                location=location,
                evidence=evidence,
                current_path=candidate_path,
                value=candidate_value,
                payload=payload,
                subtype=subtype,
                representation_candidates=representation_candidates,
                check=check,
                detail=(
                    f"same payload reappears at {format_path(candidate_path)} with subtype "
                    f"{subtype}, certified representation is subtype "
                    f"{evidence.fingerprint.subtype}"
                ),
            )

        if len(representation_candidates) > 1:
            return IdentityResolution(
                status=ResolutionStatus.AMBIGUOUS,
                location=location,
                evidence=evidence,
                representation_candidates=representation_candidates,
                check=check,
                detail=(
                    f"{len(representation_candidates)} positions hold the certified payload "
                    "in a different representation; supplementary evidence is required"
                ),
            )

        return IdentityResolution(
            status=ResolutionStatus.MISSING,
            location=location,
            evidence=evidence,
            candidates=exact_candidates,
            representation_candidates=representation_candidates,
            check=check,
            detail="certified identity bytes could not be located in the document",
        )

    def _unresolved(
        self,
        evidence: IdentityEvidence,
        location: IdentityLocation,
        check: EvidenceCheck,
        current_value: Any,
    ) -> IdentityResolution:
        if check.ok:
            status = ResolutionStatus.VERIFIED
        elif check.bytes_match and not check.subtype_match:
            status = ResolutionStatus.REPRESENTATION_CHANGED
        elif check.present:
            status = ResolutionStatus.MISSING
        else:
            status = ResolutionStatus.MISSING
        return IdentityResolution(
            status=status,
            location=location,
            evidence=evidence,
            current_path=location.path if check.present else None,
            value=current_value if check.present else None,
            check=check,
            detail=check.detail,
        )

    def _search(
        self,
        doc: Mapping[str, Any],
        recorded_path: tuple[PathElement, ...],
        fingerprint: BinaryFingerprint,
    ) -> tuple[list[tuple[PathElement, ...]], list[tuple[PathElement, ...]]]:
        """Find exact and representation-only matches for a fingerprint.

        When the recorded path crosses an array slot, the search stays inside
        that array and preserves the field suffix (so sibling measurement
        fields with identical bytes are not mistaken for the identity role).
        """
        exact: list[tuple[PathElement, ...]] = []
        representation: list[tuple[PathElement, ...]] = []

        slot_index = _last_index_position(recorded_path)
        if self.search_within_array and slot_index is not None:
            array_path = recorded_path[:slot_index]
            suffix = recorded_path[slot_index + 1 :]
            found, array_value = get_at_path(doc, array_path)
            if (
                found
                and isinstance(array_value, Sequence)
                and not isinstance(array_value, (str, bytes))
            ):
                for index, item in enumerate(array_value):
                    candidate_path = (*array_path, index, *suffix)
                    if suffix:
                        found_item, value = get_at_path(item, suffix)
                        if not found_item:
                            continue
                    else:
                        value = item
                    self._classify_candidate(
                        value, candidate_path, fingerprint, exact, representation
                    )
                return _dedupe_paths(exact), _dedupe_paths(representation)

        for path, value in iter_binary_values(doc):
            self._classify_candidate(value, path, fingerprint, exact, representation)
        return _dedupe_paths(exact), _dedupe_paths(representation)

    @staticmethod
    def _classify_candidate(
        value: Any,
        path: tuple[PathElement, ...],
        fingerprint: BinaryFingerprint,
        exact: list[tuple[PathElement, ...]],
        representation: list[tuple[PathElement, ...]],
    ) -> None:
        if fingerprint.matches(value):
            exact.append(path)
        elif fingerprint.same_payload(value):
            representation.append(path)

    def resolve_document(
        self,
        doc: Mapping[str, Any],
        *,
        collection: str | None = None,
        document_id: Any = None,
        version: str | int | None = None,
        evidences: Iterable[IdentityEvidence] | None = None,
        locations: Iterable[IdentityLocation] | None = None,
    ) -> list[IdentityResolution]:
        if evidences is not None:
            targets: list[IdentityEvidence | IdentityLocation] = list(evidences)
        elif locations is not None:
            targets = list(locations)
        else:
            if document_id is None and isinstance(doc, Mapping):
                document_id = doc.get("_id")
            targets = self.registry.for_document(document_id, collection)
        return [self.resolve(doc, target, current_version=version) for target in targets]

    def read_payload(
        self,
        doc: Mapping[str, Any],
        location: IdentityLocation | IdentityEvidence | PathLike,
        *,
        current_version: str | int | None = None,
    ) -> bytes:
        if not isinstance(location, (IdentityLocation, IdentityEvidence)):
            location = IdentityLocation(
                collection=None, document_id=None, path=parse_path(location)
            )
        resolution = self.resolve(doc, location, current_version=current_version)
        if not resolution.trusted or resolution.payload is None:
            raise IdentityVerificationError(
                f"cannot read verified identity at {resolution.location.dotted}: "
                f"{resolution.status.value} - {resolution.detail}"
            )
        return resolution.payload

    def read_verified(
        self,
        doc: Mapping[str, Any],
        target: IdentityEvidence | IdentityLocation,
    ) -> bytes:
        """Fast verified read on the unchanged-position happy path.

        This avoids allocating :class:`IdentityResolution` and
        :class:`EvidenceCheck` objects for latency-sensitive read loops.  It
        verifies subtype and content against the certified fingerprint (using
        the retained payload for an in-memory exact comparison when available)
        and returns the original identity bytes.  Use :meth:`resolve` when
        slot-move relocation, ambiguity reporting or a full audit record is
        needed.
        """
        if isinstance(target, IdentityEvidence):
            evidence = target
        else:
            evidence = self.registry.get(target)
            if evidence is None or not evidence.active:
                raise IdentityVerificationError(f"no active evidence for location {target.dotted}")
        if not evidence.active:
            raise IdentityVerificationError(f"evidence for {evidence.location.dotted} is revoked")
        found, value = get_at_path(doc, evidence.location.path)
        parts = binary_parts(value) if found else None
        if parts is None:
            raise IdentityVerificationError(
                f"no BSON binary at certified position {evidence.location.dotted}"
            )
        payload, subtype = parts
        fingerprint = evidence.fingerprint
        if subtype != fingerprint.subtype or len(payload) != fingerprint.length:
            raise IdentityVerificationError(
                f"representation mismatch at {evidence.location.dotted}: "
                f"expected subtype {fingerprint.subtype}, got {subtype}"
            )
        if evidence.payload is not None:
            content_ok = payload == evidence.payload
        else:
            content_ok = hashlib.sha256(payload).digest() == fingerprint.digest
        if not content_ok:
            raise IdentityVerificationError(
                f"bytes mismatch at certified position {evidence.location.dotted}"
            )
        return payload


def verify_document(
    doc: Mapping[str, Any], registry: IdentityRegistry, *, version: str | int | None = None
) -> list[IdentityResolution]:
    """Resolve every registered identity for ``doc``."""
    return IdentityResolver(registry).resolve_document(doc, version=version)


def _last_index_position(path: Sequence[PathElement]) -> int | None:
    for position in range(len(path) - 1, -1, -1):
        if isinstance(path[position], int):
            return position
    return None


def _dedupe_paths(paths: Iterable[tuple[PathElement, ...]]) -> list[tuple[PathElement, ...]]:
    seen: set[tuple[PathElement, ...]] = set()
    result: list[tuple[PathElement, ...]] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            result.append(path)
    return result


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


@dataclass
class MigrationWrite:
    """A single document update required to restore a certified identity."""

    document_id: Any
    path: tuple[PathElement, ...]
    value: Any
    reason: str
    evidence: IdentityEvidence
    collection: str | None = None

    def to_update(self) -> dict[str, Any]:
        """Return a PyMongo-style ``$set`` update document."""
        return {"$set": {format_dot_path(self.path): self.value}}

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "collection": self.collection,
            "path": format_path(self.path),
            "reason": self.reason,
            "subtype": self.evidence.fingerprint.subtype,
            "identity_id": self.evidence.identity_id,
            "source": self.evidence.source,
        }


@dataclass
class MigrationRebase:
    """A provenance location updated to follow a moved array slot."""

    document_id: Any
    old_path: tuple[PathElement, ...]
    new_path: tuple[PathElement, ...]
    evidence: IdentityEvidence
    collection: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "collection": self.collection,
            "old_path": format_path(self.old_path),
            "new_path": format_path(self.new_path),
            "identity_id": self.evidence.identity_id,
        }


@dataclass
class DocumentMigrationOutcome:
    """Migration result for one document."""

    document_id: Any
    status: str = MigrationStatus.UNTRACKED.value
    resolutions: list[IdentityResolution] = field(default_factory=list)
    writes: list[MigrationWrite] = field(default_factory=list)
    rebases: list[MigrationRebase] = field(default_factory=list)
    error: str | None = None

    @property
    def migrated(self) -> bool:
        return bool(self.writes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "status": self.status,
            "writes": [write.to_dict() for write in self.writes],
            "rebases": [rebase.to_dict() for rebase in self.rebases],
            "resolutions": [resolution.to_dict() for resolution in self.resolutions],
            "error": self.error,
        }


class MigrationReport:
    """Aggregate counters and outcomes of a migration run."""

    def __init__(self) -> None:
        self.scanned: int = 0
        self.tracked: int = 0
        self.migrated: int = 0
        self.already_correct: int = 0
        self.rebased: int = 0
        self.ambiguous: int = 0
        self.missing: int = 0
        self.representation_repaired: int = 0
        self.unverified: int = 0
        self.untracked: int = 0
        self.errors: int = 0
        self.writes: int = 0
        self.rebases_count: int = 0
        self.elapsed_seconds: float = 0.0
        self.outcomes: list[DocumentMigrationOutcome] = []
        self._started = time.perf_counter()

    def add(self, outcome: DocumentMigrationOutcome) -> None:
        self.scanned += 1
        if outcome.status == MigrationStatus.UNTRACKED.value:
            self.untracked += 1
            return
        self.tracked += 1
        self.outcomes.append(outcome)
        self.writes += len(outcome.writes)
        self.rebases_count += len(outcome.rebases)
        if outcome.error:
            self.errors += 1
        if outcome.writes:
            self.migrated += 1
            if any(write.reason == "restore_representation" for write in outcome.writes):
                self.representation_repaired += 1
        if outcome.rebases:
            self.rebased += 1
        statuses = {resolution.status for resolution in outcome.resolutions}
        if ResolutionStatus.AMBIGUOUS in statuses:
            self.ambiguous += 1
        if ResolutionStatus.MISSING in statuses:
            self.missing += 1
        if ResolutionStatus.UNVERIFIED in statuses:
            self.unverified += 1
        if (
            not outcome.writes
            and not outcome.rebases
            and outcome.status == MigrationStatus.ALREADY_CORRECT.value
        ):
            self.already_correct += 1

    def finish(self) -> MigrationReport:
        self.elapsed_seconds = time.perf_counter() - self._started
        return self

    @property
    def migration_ratio(self) -> float:
        """Fraction of scanned documents that received at least one write."""
        return self.migrated / self.scanned if self.scanned else 0.0

    def summary(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "tracked": self.tracked,
            "migrated": self.migrated,
            "migration_ratio": self.migration_ratio,
            "already_correct": self.already_correct,
            "rebased_documents": self.rebased,
            "rebases": self.rebases_count,
            "ambiguous": self.ambiguous,
            "missing": self.missing,
            "representation_repaired": self.representation_repaired,
            "unverified": self.unverified,
            "untracked": self.untracked,
            "errors": self.errors,
            "writes": self.writes,
            "elapsed_seconds": self.elapsed_seconds,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary(),
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)


class IdentityMigrator:
    """Plan and apply representation-preserving identity migrations.

    The migrator never transforms a verified payload or changes its BSON
    subtype: generic binary stays plain bytes and custom subtype ``128`` stays
    ``Binary(..., 128)``.  It only (a) restores a certified representation
    when a previous write drifted, and (b) rebases provenance locations after
    array slot moves.  Everything else is reported and left untouched.
    """

    def __init__(
        self,
        registry: IdentityRegistry | None = None,
        resolver: IdentityResolver | None = None,
        *,
        rebase_registry: bool = True,
        repair_representation: bool = True,
    ) -> None:
        self.registry = registry if registry is not None else IdentityRegistry()
        self.resolver = resolver if resolver is not None else IdentityResolver(self.registry)
        self.rebase_registry = rebase_registry
        self.repair_representation = repair_representation

    def migrate_document(
        self,
        doc: Mapping[str, Any],
        *,
        collection: str | None = None,
        document_id: Any = None,
        version: str | int | None = None,
        evidences: Iterable[IdentityEvidence] | None = None,
        apply: bool = True,
    ) -> DocumentMigrationOutcome:
        if document_id is None and isinstance(doc, Mapping):
            document_id = doc.get("_id")
        outcome = DocumentMigrationOutcome(document_id=document_id)
        try:
            if evidences is not None:
                evidence_list = list(evidences)
            else:
                evidence_list = self.registry.for_document(document_id, collection)
                if not evidence_list:
                    evidence_list = self.registry.for_document_id(document_id)
            if not evidence_list:
                outcome.status = MigrationStatus.UNTRACKED.value
                return outcome

            worst: ResolutionStatus | None = None
            for evidence in evidence_list:
                resolution = self.resolver.resolve(doc, evidence, current_version=version)
                outcome.resolutions.append(resolution)
                worst = _worse_status(worst, resolution.status)

                if resolution.status == ResolutionStatus.RELOCATED:
                    assert resolution.current_path is not None
                    if self.rebase_registry and resolution.current_path != evidence.location.path:
                        self.registry.rebase(evidence, resolution.current_path)
                        outcome.rebases.append(
                            MigrationRebase(
                                document_id=document_id,
                                old_path=evidence.location.path,
                                new_path=resolution.current_path,
                                evidence=evidence,
                                collection=collection,
                            )
                        )
                    self._maybe_repair(doc, outcome, resolution, evidence, collection, document_id)
                elif resolution.status == ResolutionStatus.VERIFIED:
                    self._maybe_repair(doc, outcome, resolution, evidence, collection, document_id)
                elif resolution.status == ResolutionStatus.REPRESENTATION_CHANGED:
                    self._maybe_repair(doc, outcome, resolution, evidence, collection, document_id)

            if outcome.writes:
                outcome.status = MigrationStatus.MIGRATED.value
            elif outcome.rebases:
                outcome.status = MigrationStatus.REBASED.value
            elif worst == ResolutionStatus.VERIFIED:
                outcome.status = MigrationStatus.ALREADY_CORRECT.value
            elif worst is not None:
                outcome.status = worst.value
            else:
                outcome.status = MigrationStatus.ALREADY_CORRECT.value

            if apply and outcome.writes:
                for write in outcome.writes:
                    set_at_path(doc, write.path, write.value)  # type: ignore[arg-type]
        except Exception as exc:  # one bad document must not abort a batch
            outcome.status = MigrationStatus.ERROR.value
            outcome.error = f"{type(exc).__name__}: {exc}"
        return outcome

    def _maybe_repair(
        self,
        doc: Mapping[str, Any],
        outcome: DocumentMigrationOutcome,
        resolution: IdentityResolution,
        evidence: IdentityEvidence,
        collection: str | None,
        document_id: Any,
    ) -> None:
        if resolution.payload is None or resolution.current_path is None:
            return
        certified_subtype = evidence.fingerprint.subtype
        current_subtype = resolution.subtype
        if current_subtype == certified_subtype:
            return
        if not self.repair_representation:
            return
        if resolution.status not in (
            ResolutionStatus.VERIFIED,
            ResolutionStatus.RELOCATED,
            ResolutionStatus.REPRESENTATION_CHANGED,
        ):
            return
        # Only repair when the current payload is byte-identical to the
        # certified fingerprint (a pure representation drift).  A changed
        # payload is never overwritten.
        if not evidence.fingerprint.same_payload(resolution.value):
            return
        write = MigrationWrite(
            document_id=document_id,
            path=resolution.current_path,
            value=canonical_binary(resolution.payload, certified_subtype),
            reason="restore_representation",
            evidence=evidence,
            collection=collection,
        )
        outcome.writes.append(write)

    def migrate_documents(
        self,
        documents: Iterable[Mapping[str, Any]],
        *,
        collection: str | None = None,
        version: str | int | None = None,
        on_outcome: Callable[[DocumentMigrationOutcome], None] | None = None,
        apply: bool = True,
    ) -> MigrationReport:
        report = MigrationReport()
        for doc in documents:
            outcome = self.migrate_document(
                doc, collection=collection, version=version, apply=apply
            )
            report.add(outcome)
            if on_outcome is not None:
                on_outcome(outcome)
        return report.finish()


def migrate_documents(
    documents: Iterable[Mapping[str, Any]],
    registry: IdentityRegistry,
    *,
    collection: str | None = None,
    **migrator_options: Any,
) -> MigrationReport:
    """Functional shortcut: migrate ``documents`` using ``registry``."""
    migrator = IdentityMigrator(registry, **migrator_options)
    return migrator.migrate_documents(documents, collection=collection)


def _worse_status(current: ResolutionStatus | None, incoming: ResolutionStatus) -> ResolutionStatus:
    order = {
        ResolutionStatus.VERIFIED: 0,
        ResolutionStatus.RELOCATED: 1,
        ResolutionStatus.REPRESENTATION_CHANGED: 2,
        ResolutionStatus.UNVERIFIED: 3,
        ResolutionStatus.MISSING: 4,
        ResolutionStatus.AMBIGUOUS: 5,
    }
    if current is None or order[incoming] > order[current]:
        return incoming
    return current
