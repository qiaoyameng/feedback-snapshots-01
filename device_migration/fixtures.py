"""Build the legacy samples as real BSON documents.

Every value that matters is written with ``bson.encode`` from this checkout.  The
``artifacts/originals`` directory therefore contains actual BSON bytes, so a
reader can inspect element type and subtype without trusting this report.
"""

from __future__ import annotations

import json
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

import bson
import pymongo
from bson.binary import Binary, UuidRepresentation

from .model import Batch, Device, HistoricalRef, origin_identity, uuid_to_payload


def _legacy_uuid(payload: bytes) -> Binary:
    """Write a legacy UUID payload without choosing a representation."""
    return Binary(payload, 3)


def _standard_uuid(value: uuid.UUID) -> Binary:
    return Binary.from_uuid(value, UuidRepresentation.STANDARD)


def _ref(
    ref_id: str,
    source_device: str,
    origin: Binary,
    note: str,
    target: str,
) -> HistoricalRef:
    return HistoricalRef(
        ref_id=ref_id,
        source_device=source_device,
        origin=origin,
        note=note,
        target=target,
    )


def _device(device_id: str, value: uuid.UUID, label: str) -> Device:
    return Device(device_id=device_id, identity=value, label=label)


# ---------------------------------------------------------------------------
# Batch A: old inventory did not record whether Java or C# wrote the UUID.
# The representation is global to the inventory, so there are only two source
# hypotheses.  R1 and R2 each have two type-compatible current devices.  Under
# CSHARP_LEGACY both resolve; under JAVA_LEGACY both resolve too.  The mixed
# branch (Java for R1, C# for R2) would force both refs onto D2 and is rejected
# by the batch-wide one-to-one rule.
# ---------------------------------------------------------------------------

R1_PAYLOAD = bytes.fromhex("7766554433221100ffeeddccbbaa9988")  # Java bytes of D1
R2_PAYLOAD = bytes.fromhex("11003322776655448899aabbccddeeff")  # Java bytes of D2
D1 = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff")
D2 = uuid.UUID("44556677-2233-0011-ffee-ddccbbaa9988")
D3 = uuid.UUID("22330011-6677-4455-8899-aabbccddeeff")


def ambiguous_batch() -> Batch:
    refs = {
        "R1": _ref(
            "R1",
            "sensor-A",
            _legacy_uuid(R1_PAYLOAD),
            "Daily report: sensor-A references parent-B through an old subtype-3 UUID.",
            "parent-B",
        ),
        "R2": _ref(
            "R2",
            "gateway-C",
            _legacy_uuid(R2_PAYLOAD),
            "Second daily report uses a different subtype-3 payload.",
            "parent-D",
        ),
    }
    devices = {
        "D1": _device("D1", D1, "parent-B current record"),
        "D2": _device("D2", D2, "shared candidate current record"),
        "D3": _device("D3", D3, "parent-D current record"),
    }
    return Batch(name="ambiguous_no_java_record", refs=refs, devices=devices)


# ---------------------------------------------------------------------------
# Batch B: a genuine ordinary Binary (subtype 0).  Its 16 bytes are identical
# to the standard UUID payload of D4, but the BSON element type is not a UUID
# type.  It must remain readable exactly as written.
# ---------------------------------------------------------------------------

D4 = uuid.UUID("aabbccdd-eeff-0011-2233-445566778899")
D4_STANDARD_PAYLOAD = uuid_to_payload(D4, "STANDARD")


def plain_binary_batch() -> Batch:
    refs = {
        "R3": _ref(
            "R3",
            "sensor-E",
            Binary(D4_STANDARD_PAYLOAD, 0),
            "Plain Binary that happens to have the same 16 bytes as D4's UUID payload.",
            "parent-F",
        ),
    }
    devices = {
        "D4": _device("D4", D4, "current record whose UUID bytes collide with R3"),
        "D5": _device(
            "D5",
            uuid.UUID("01020304-0506-0708-090a-0b0c0d0e0f10"),
            "unrelated control device",
        ),
    }
    return Batch(name="plain_binary_same_bytes", refs=refs, devices=devices)


# ---------------------------------------------------------------------------
# Batch B2: one old subtype-3 element and one ordinary Binary element with
# exactly the same 16 bytes.  The legacy element can be a UUID; the ordinary
# Binary cannot.  This is the "same string, different BSON type" control pair.
# ---------------------------------------------------------------------------

def same_bytes_pair_batch() -> Batch:
    payload = R2_PAYLOAD
    refs = {
        "R4": _ref(
            "R4",
            "sensor-G",
            _legacy_uuid(payload),
            "Legacy subtype-3 element whose 16 bytes equal R5's payload.",
            "parent-H",
        ),
        "R5": _ref(
            "R5",
            "sensor-I",
            Binary(payload, 0),
            "Ordinary Binary subtype 0; readable as written, never a UUID.",
            "parent-J",
        ),
    }
    devices = {
        "D2": _device("D2", D2, "candidate for the legacy element only"),
        "D3": _device("D3", D3, "candidate for the legacy element's other representation"),
        "D6": _device(
            "D6",
            uuid.UUID("66778899-aabb-ccdd-eeff-001122334455"),
            "control device",
        ),
    }
    return Batch(name="same_bytes_legacy_and_plain", refs=refs, devices=devices)


# ---------------------------------------------------------------------------
# Batch C: supervisor supplies the actual source representation and one
# verifiable old-to-new device correspondence.
# ---------------------------------------------------------------------------

def supervisor_batch() -> Batch:
    batch = ambiguous_batch()
    batch.name = "supervisor_evidence"
    return batch


# ---------------------------------------------------------------------------
# Batch D: two different historical devices are asserted to share D2.  That
# evidence set is internally inconsistent with the batch-wide one-to-one rule.
# ---------------------------------------------------------------------------

def conflict_batch() -> Batch:
    batch = ambiguous_batch()
    batch.name = "conflicting_evidence"
    return batch


def standard_uuid_batch() -> Batch:
    """A subtype-4 row is unambiguous and must decode under STANDARD."""
    value = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff")
    refs = {
        "R6": _ref(
            "R6",
            "sensor-K",
            _standard_uuid(value),
            "Standard subtype-4 element, unaffected by legacy byte order.",
            "parent-L",
        )
    }
    devices = {
        "D1": _device("D1", value, "standard identity for R6"),
        "D7": _device(
            "D7",
            uuid.UUID("8899aabb-ccdd-eeff-0011-223344556677"),
            "control device",
        ),
    }
    return Batch(name="standard_uuid", refs=refs, devices=devices)


BATCH_FACTORIES = {
    "ambiguous_no_java_record": ambiguous_batch,
    "standard_uuid": standard_uuid_batch,
    "plain_binary_same_bytes": plain_binary_batch,
    "same_bytes_legacy_and_plain": same_bytes_pair_batch,
    "supervisor_evidence": supervisor_batch,
    "conflicting_evidence": conflict_batch,
}


@dataclass(frozen=True)
class EvidenceCard:
    evidence_id: str
    kind: str
    ref_id: str
    claimed_device: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {
            "evidence_id": self.evidence_id,
            "kind": self.kind,
            "ref_id": self.ref_id,
            "claimed_device": self.claimed_device,
            "detail": self.detail,
        }


# The supervisor's actual record for the ambiguous old inventory: the source
# driver wrote legacy UUIDs with the C# byte order.  The mapping card for R1
# says the old record was already verified to have become D2.
SUPERVISOR_REPRESENTATION = "CSHARP_LEGACY"
SUPERVISOR_MAPPING = EvidenceCard(
    evidence_id="EV-MAP-R1-D2",
    kind="verified_old_to_new",
    ref_id="R1",
    claimed_device="D2",
    detail="Supervisor's migration workbook row for old device R1 maps to current D2.",
)

# Two cards that each look plausible in isolation.  Together they force R1 and
# R2 to the same current identity, which is forbidden.
CONFLICT_CARDS = (
    EvidenceCard(
        evidence_id="EV-CONFLICT-R1-D2",
        kind="verified_old_to_new",
        ref_id="R1",
        claimed_device="D2",
        detail="Card claims old sensor-A's R1 became D2.",
    ),
    EvidenceCard(
        evidence_id="EV-CONFLICT-R2-D2",
        kind="verified_old_to_new",
        ref_id="R2",
        claimed_device="D2",
        detail="Card claims old gateway-C's R2 also became D2.",
    ),
)


BUILD_SPECS = {
    "python": sys.version.split()[0],
    "pymongo": pymongo.version,
    "bson_file": bson.__file__,
    "has_c": bson.has_c(),
    "default_codec_uuid_representation": "UNSPECIFIED",
}


def _origin_json(origin: Binary) -> dict[str, object]:
    return {
        "bson_type": "binData",
        "subtype": origin.subtype,
        "hex": bytes(origin).hex(),
        "length": len(origin),
        "identity": origin_identity(origin),
    }


def _ref_document(ref: HistoricalRef) -> dict[str, object]:
    return {
        "_id": ref.ref_id,
        "kind": "historical_relation",
        "source_device": ref.source_device,
        "target_label": ref.target,
        "origin": ref.origin,
        "note": ref.note,
    }


def _device_document(device: Device) -> dict[str, object]:
    return {
        "_id": device.device_id,
        "label": device.label,
        "identity": _standard_uuid(device.identity),
        "identity_uuid": str(device.identity),
    }


def persist_originals(batch: Batch, root: str | Path) -> dict[str, Path]:
    """Encode every inventory row to real BSON and return the saved paths."""
    root = Path(root)
    originals = root / "originals"
    originals.mkdir(parents=True, exist_ok=True)
    saved: dict[str, Path] = {}
    for ref_id, ref in batch.refs.items():
        payload = bson.encode(_ref_document(ref))
        path = originals / f"{batch.name}__ref__{ref_id}.bson"
        path.write_bytes(payload)
        batch.originals[ref_id] = payload
        saved[ref_id] = path
    for device_id, device in batch.devices.items():
        payload = bson.encode(_device_document(device))
        path = originals / f"{batch.name}__device__{device_id}.bson"
        path.write_bytes(payload)
        batch.originals[device_id] = payload
        saved[device_id] = path
    return saved


def load_batch(name: str, root: str | Path) -> Batch:
    """Rebuild a batch from its stored BSON originals.

    The BSON files are the source of truth for origin identity.  Reading the
    ``origin`` field back with default (UNSPECIFIED) options yields ``Binary``
    for subtype 3/4 and ``bytes`` for subtype 0.
    """
    root = Path(root)
    batch = BATCH_FACTORIES[name]()
    originals = root / "originals"
    for ref_id in batch.refs:
        payload = (originals / f"{name}__ref__{ref_id}.bson").read_bytes()
        batch.originals[ref_id] = payload
    for device_id in batch.devices:
        payload = (originals / f"{name}__device__{device_id}.bson").read_bytes()
        batch.originals[device_id] = payload
    return batch


def build_samples(root: str | Path) -> dict[str, dict[str, Path]]:
    """Write all batches and return artifact paths keyed by batch and name."""
    root = Path(root)
    paths: dict[str, dict[str, Path]] = {}
    for name, factory in BATCH_FACTORIES.items():
        paths[name] = persist_originals(factory(), root)

    manifest = {
        "build": BUILD_SPECS,
        "batches": {},
    }
    for name, factory in BATCH_FACTORIES.items():
        batch = factory()
        manifest["batches"][name] = {
            "files": {key: str(path.relative_to(root)) for key, path in paths[name].items()},
            "refs": {
                ref_id: {
                    "identity": ref.identity,
                    "origin": _origin_json(ref.origin),
                    "source_device": ref.source_device,
                    "target": ref.target,
                    "note": ref.note,
                    "type_compatible_representations": (
                        ["JAVA_LEGACY", "CSHARP_LEGACY"] if ref.is_legacy_uuid else
                        ["STANDARD"] if ref.is_standard_uuid else
                        []
                    ),
                }
                for ref_id, ref in batch.refs.items()
            },
            "devices": {
                device_id: {
                    "identity": str(device.identity),
                    "label": device.label,
                }
                for device_id, device in batch.devices.items()
            },
        }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return paths
