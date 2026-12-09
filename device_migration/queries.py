"""Two query versions and an evidence ledger over real BSON originals.

The rehearsal keeps three distinct questions apart:

``origin_query`` (old, byte-blind)
    Compare the stored payload bytes to a candidate UUID's RFC 4122 bytes.
    This is the pre-migration query shape.  It has no idea whether the old value
    was Binary subtype 0, subtype 3, or subtype 4, so a subtype-0 blob whose 16
    bytes equal a UUID can "match".

``legacy_uuid_query`` (old, subtype-3 aware)
    Interpret a subtype-3 payload with an explicitly supplied legacy
    representation, then look for a current UUID identity.  Without a
    representation this query is undefined; it must not guess.

``typed_query`` (new)
    Interpret the old origin according to its actual BSON type and a pinned
    representation, then compare the resulting UUID (materialized in the current
    collection as subtype 4).  Ordinary Binary has no UUID interpretation here,
    so it never matches a UUID identity merely because the bytes agree.

Predicates are implemented over decoded values so the rehearsal runs without a
server.  ``filter_document`` returns the equivalent MongoDB equality filter
(``{"$binary": {"subType": ..., "base64": ...}}``); MongoDB equality includes the
subtype, which is why the typed form is safe for the migration index.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass

from bson.binary import Binary, UUID_SUBTYPE

from .model import Batch, Representation, payload_to_uuid


def version_query(origin: object, candidate_uuid: uuid.UUID) -> str:
    """Old byte-blind query: RFC 4122 bytes only."""
    return "match" if bytes(origin) == candidate_uuid.bytes else "no-match"


def legacy_uuid_query(
    origin: object, candidate_uuid: uuid.UUID, representation: Representation
) -> str:
    """Old subtype-3 query with an explicit representation."""
    if not isinstance(origin, Binary) or origin.subtype != 3 or len(origin) != 16:
        return "not-applicable"
    try:
        value = payload_to_uuid(bytes(origin), representation)
    except ValueError:
        return "not-applicable"
    return "match" if value == candidate_uuid else "no-match"


def typed_query(origin: object, candidate_uuid: uuid.UUID) -> str:
    """New query: BSON type + subtype 4 + UUID payload must agree."""
    if not isinstance(origin, Binary):
        # subtype 0 decodes to bytes; it is not a UUID identity.
        return "not-a-uuid-type"
    if len(origin) != 16:
        return "not-a-uuid-type"
    if origin.subtype == 3:
        # Cannot evaluate without a pinned source representation.
        return "representation-required"
    if origin.subtype == 4:
        value = payload_to_uuid(bytes(origin), "STANDARD")
        return "match" if value == candidate_uuid else "no-match"
    return "not-a-uuid-type"


def typed_query_with_representation(
    origin: object, candidate_uuid: uuid.UUID, representation: Representation
) -> str:
    """New query after the source representation is pinned by evidence."""
    if not isinstance(origin, Binary) or len(origin) != 16:
        return "not-a-uuid-type"
    if origin.subtype == 3:
        value = payload_to_uuid(bytes(origin), representation)
        return "match" if value == candidate_uuid else "no-match"
    if origin.subtype == 4:
        value = payload_to_uuid(bytes(origin), "STANDARD")
        return "match" if value == candidate_uuid else "no-match"
    return "not-a-uuid-type"


def filter_document(value: Binary) -> dict[str, object]:
    """MongoDB equality filter preserving the BSON subtype."""
    return {
        "$binary": {
            "subType": f"{value.subtype:02x}",
            "base64": base64.b64encode(bytes(value)).decode("ascii"),
        }
    }


def filter_matches(document_value: object, candidate: Binary) -> bool:
    """Evaluate a MongoDB ``$binary`` equality filter against a decoded value.

    MongoDB equality includes the subtype: ``{"$binary": {"subType": "00",
    ...}}`` does not match a subtype-4 value with the same bytes.  We round-trip
    the filter through ``bson.json_util`` with ``UNSPECIFIED`` so subtype 4
    stays a ``Binary`` (the default JSONOptions would hand back a ``UUID``), then
    compare ``Binary`` equality, which includes both subtype and payload.
    """
    from bson import json_util
    from bson.binary import UuidRepresentation

    opts = json_util.JSONOptions(
        uuid_representation=UuidRepresentation.UNSPECIFIED
    )
    parsed = json_util.loads(
        json_util.dumps({"v": filter_document(candidate)}, json_options=opts),
        json_options=opts,
    )["v"]
    if isinstance(document_value, bytes) and not isinstance(document_value, Binary):
        # A subtype-0 element decodes to plain bytes; materialize it as Binary 0
        # so the comparison sees the BSON subtype.
        document_value = Binary(document_value, 0)
    return isinstance(parsed, Binary) and parsed == document_value


@dataclass(frozen=True)
class QueryRow:
    ref_id: str
    device_id: str
    origin_identity: str
    candidate_identity: str
    origin_query: str
    legacy_uuid_query: dict[str, str]
    typed_query: str

    def as_dict(self) -> dict[str, object]:
        return {
            "ref_id": self.ref_id,
            "device_id": self.device_id,
            "origin_identity": self.origin_identity,
            "candidate_identity": self.candidate_identity,
            "origin_query": self.origin_query,
            "legacy_uuid_query": dict(self.legacy_uuid_query),
            "typed_query": self.typed_query,
        }


def query_rows(batch: Batch) -> list[QueryRow]:
    from .model import origin_identity

    rows: list[QueryRow] = []
    for ref_id, ref in batch.refs.items():
        origin = batch.read_origin(ref_id)
        for device in batch.devices.values():
            candidate = Binary(device.identity.bytes, UUID_SUBTYPE)
            rows.append(
                QueryRow(
                    ref_id=ref_id,
                    device_id=device.device_id,
                    origin_identity=origin_identity(origin),
                    candidate_identity=origin_identity(candidate),
                    origin_query=version_query(origin, device.identity),
                    legacy_uuid_query={
                        rep: legacy_uuid_query(origin, device.identity, rep)
                        for rep in ("JAVA_LEGACY", "CSHARP_LEGACY")
                    },
                    typed_query=typed_query(origin, device.identity),
                )
            )
    return rows


def divergence(batch: Batch) -> dict[str, list[str]]:
    """Refs where the old byte-blind query and the new typed query disagree."""
    result: dict[str, dict[str, list[str]]] = {}
    for ref_id in batch.refs:
        origin = batch.read_origin(ref_id)
        old_hits = [
            d.device_id for d in batch.devices.values()
            if version_query(origin, d.identity) == "match"
        ]
        new_hits = [
            d.device_id for d in batch.devices.values()
            if typed_query(origin, d.identity) == "match"
        ]
        if old_hits != new_hits:
            result[ref_id] = {"old_bytes": old_hits, "new_typed": new_hits}
    return result
