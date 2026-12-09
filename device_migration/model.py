"""Domain model for legacy device identity governance.

Three facts are kept independent because conflating them is the migration bug:

1. **Origin representation** - the BSON element type/subtype and exact payload
   actually stored in the old inventory.
2. **Source driver representation** - the byte-order convention the old driver
   used for legacy subtype-3 values.  It is a property of the writer and applies
   to the whole old inventory, not to individual rows.
3. **Registry constraint** - every historical reference must map to one current
   device, and one current device may support at most one reference in the same
   batch (one-to-one device registration).

A candidate is legal only when all three agree.  A globally pinned source
representation plus one verified old-to-new correspondence is therefore enough
to eliminate ambiguity for the whole batch.
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from typing import Literal

from bson.binary import OLD_UUID_SUBTYPE, UUID_SUBTYPE, Binary, UuidRepresentation

Representation = Literal["JAVA_LEGACY", "CSHARP_LEGACY", "PYTHON_LEGACY", "STANDARD"]
SourceRepresentation = Literal["JAVA_LEGACY", "CSHARP_LEGACY"]
LEGACY_REPRESENTATIONS: tuple[SourceRepresentation, ...] = ("JAVA_LEGACY", "CSHARP_LEGACY")
ALL_REPRESENTATIONS: tuple[Representation, ...] = (
    "PYTHON_LEGACY",
    "JAVA_LEGACY",
    "CSHARP_LEGACY",
    "STANDARD",
)

_REPRESENTATION_TO_BSON = {
    "JAVA_LEGACY": UuidRepresentation.JAVA_LEGACY,
    "CSHARP_LEGACY": UuidRepresentation.CSHARP_LEGACY,
    "PYTHON_LEGACY": UuidRepresentation.PYTHON_LEGACY,
    "STANDARD": UuidRepresentation.STANDARD,
}


def payload_to_uuid(payload: bytes, representation: Representation) -> uuid.UUID:
    """Decode a UUID payload exactly the way the frozen bson code does."""
    if len(payload) != 16:
        raise ValueError(f"UUID payload must be 16 bytes, got {len(payload)}")
    subtype = UUID_SUBTYPE if representation == "STANDARD" else OLD_UUID_SUBTYPE
    return Binary(payload, subtype).as_uuid(_REPRESENTATION_TO_BSON[representation])


def uuid_to_payload(value: uuid.UUID, representation: Representation) -> bytes:
    """Write a UUID payload exactly the way the frozen bson code does."""
    return bytes(Binary.from_uuid(value, _REPRESENTATION_TO_BSON[representation]))


def origin_identity(value: object) -> str:
    """Return an explicit, type-carrying origin identity.

    Keeping ``binData[subtype]`` prevents a subtype-0 blob from being treated as
    a UUID only because its bytes happen to match one.
    """
    if isinstance(value, Binary):
        return f"binData[{value.subtype}]:{bytes(value).hex()}"
    if isinstance(value, bytes):
        return f"binData[0]:{value.hex()}"
    if isinstance(value, uuid.UUID):
        return f"uuid:{value}"
    raise TypeError(f"unsupported origin identity: {type(value)!r}")


@dataclass(frozen=True)
class HistoricalRef:
    """One legacy daily-report relationship reference."""

    ref_id: str
    source_device: str
    origin: Binary
    note: str
    target: str

    @property
    def identity(self) -> str:
        return origin_identity(self.origin)

    @property
    def is_legacy_uuid(self) -> bool:
        return self.origin.subtype == OLD_UUID_SUBTYPE and len(self.origin) == 16

    @property
    def is_standard_uuid(self) -> bool:
        return self.origin.subtype == UUID_SUBTYPE and len(self.origin) == 16

    @property
    def is_plain_binary(self) -> bool:
        return self.origin.subtype == 0


@dataclass(frozen=True)
class Device:
    """A current device record with a canonical UUID identity."""

    device_id: str
    identity: uuid.UUID
    label: str


@dataclass(frozen=True)
class SupportPath:
    """One historical reference resolved to one current device."""

    ref_id: str
    device_id: str
    representation: Representation


@dataclass
class Interpretation:
    """A whole-batch interpretation and its derived support relation."""

    source_representation: SourceRepresentation | None
    support: tuple[SupportPath, ...]
    index: dict[str, str]
    unresolved: tuple[str, ...]
    retained: tuple[str, ...] = ()
    rejected: tuple[dict[str, object], ...] = ()

    @property
    def is_total(self) -> bool:
        """Every mappable ref resolved and no evidence was contradicted."""
        return not self.unresolved and not self.rejected

    def as_dict(self) -> dict[str, object]:
        return {
            "source_representation": self.source_representation,
            "index": dict(self.index),
            "support": [
                {
                    "ref_id": p.ref_id,
                    "device_id": p.device_id,
                    "representation": p.representation,
                }
                for p in self.support
            ],
            "unresolved": list(self.unresolved),
            "retained": list(self.retained),
            "rejected": list(self.rejected),
        }


def _matches_for(
    refs: dict[str, HistoricalRef],
    devices: dict[str, Device],
    representation: Representation,
) -> dict[str, list[str]]:
    """All type-compatible device matches for every reference."""
    result: dict[str, list[str]] = {}
    for ref_id, ref in refs.items():
        if ref.is_legacy_uuid:
            value = payload_to_uuid(ref.origin, representation)
            matches = [d.device_id for d in devices.values() if d.identity == value]
        elif ref.is_standard_uuid:
            # Subtype 4 is unambiguous: RFC 4122 order regardless of the old
            # inventory's legacy byte order.
            value = payload_to_uuid(ref.origin, "STANDARD")
            matches = [d.device_id for d in devices.values() if d.identity == value]
        elif ref.is_plain_binary:
            # Ordinary binary is readable as written, never as a UUID.
            matches = []
        else:
            matches = []
        result[ref_id] = matches
    return result


def _one_to_one_violation(support: tuple[SupportPath, ...]) -> str | None:
    by_ref: dict[str, str] = {}
    by_device: dict[str, str] = {}
    for path in support:
        if path.ref_id in by_ref:
            return f"ref {path.ref_id} has two devices ({by_ref[path.ref_id]}, {path.device_id})"
        by_ref[path.ref_id] = path.device_id
        if path.device_id in by_device:
            return (
                f"device {path.device_id} supports two refs "
                f"({by_device[path.device_id]}, {path.ref_id})"
            )
        by_device[path.device_id] = path.ref_id
    return None


def _choose_support(
    refs: dict[str, HistoricalRef],
    matches: dict[str, list[str]],
    representation: Representation,
) -> tuple[
    tuple[SupportPath, ...],
    tuple[str, ...],
    tuple[dict[str, object], ...],
    tuple[str, ...],
]:
    """Choose one support path per mappable ref under the one-to-one rule.

    For a fixed source representation, each reference's device match is
    deterministic (at most one device carries a given UUID identity), but two
    references can collide on the same device.  Colliding combinations are
    returned as explicit rejections rather than silently dropped.
    """
    mappable = [rid for rid in refs if refs[rid].is_legacy_uuid or refs[rid].is_standard_uuid]
    plain = [rid for rid in refs if refs[rid].is_plain_binary]
    if not mappable:
        return (), (), (), tuple(plain)

    # Enumerate the Cartesian product of match lists; most refs have exactly one
    # match.  This keeps the rule visible instead of hard-coding a preference.
    choices = [matches[rid] for rid in mappable]
    accepted: list[tuple[SupportPath, ...]] = []
    rejections: list[dict[str, object]] = []
    for combo in itertools.product(*choices):
        support = tuple(
            SupportPath(
                rid,
                did,
                "STANDARD" if refs[rid].is_standard_uuid else representation,
            )
            for rid, did in zip(mappable, combo)
        )
        violation = _one_to_one_violation(support)
        if violation:
            rejections.append(
                {"support": {p.ref_id: p.device_id for p in support}, "reason": violation}
            )
        else:
            accepted.append(support)
    if len(accepted) == 1:
        unresolved = tuple(
            rid for rid in refs if not matches.get(rid) and not refs[rid].is_plain_binary
        )
        return accepted[0], unresolved, tuple(rejections), tuple(plain)
    if not accepted:
        return (), tuple(mappable), tuple(rejections), tuple(plain)
    # Multiple legal supports for one global representation: keep only the
    # intersection (refs that have the same device in every accepted support).
    shared = {
        rid
        for rid in mappable
        if len({next(p.device_id for p in s if p.ref_id == rid) for s in accepted}) == 1
    }
    support = tuple(
        next(p for p in accepted[0] if p.ref_id == rid) for rid in sorted(shared)
    )
    unresolved = tuple(
        sorted(
            (set(mappable) - shared) | {rid for rid in mappable if not matches.get(rid)}
        )
    )
    return support, unresolved, tuple(rejections), tuple(plain)


def candidate_interpretations(
    refs: dict[str, HistoricalRef],
    devices: dict[str, Device],
    *,
    source_representation: SourceRepresentation | None = None,
    evidence: dict[str, str] | None = None,
) -> list[Interpretation]:
    """Enumerate legal whole-batch interpretations.

    Parameters
    ----------
    source_representation:
        Pin the old driver's representation for the whole inventory, as a
        supervisor's migration note would.  ``None`` means the old inventory
        did not record it.
    evidence:
        Verified ``ref_id -> device_id`` correspondences.  A correspondence only
        narrows the choice when it is consistent with the assumed source
        representation and the batch-wide one-to-one rule.
    """
    evidence = evidence or {}
    unknown_refs = sorted(set(evidence) - set(refs))
    unknown_devices = sorted(set(evidence.values()) - {d.device_id for d in devices.values()})
    if unknown_refs:
        raise ValueError(f"evidence references unknown refs: {unknown_refs}")
    if unknown_devices:
        raise ValueError(f"evidence references unknown devices: {unknown_devices}")

    reps: tuple[SourceRepresentation, ...] = (
        LEGACY_REPRESENTATIONS
        if source_representation is None
        else (source_representation,)
    )

    interpretations: list[Interpretation] = []
    for rep in reps:
        matches = _matches_for(refs, devices, rep)
        support, unresolved, rejections, retained = _choose_support(refs, matches, rep)
        index = {p.ref_id: p.device_id for p in support}

        # Evidence only verifies what the source type and one-to-one rule
        # already support.  It must never create a support path: a card for a
        # plain Binary (or for a ref with no type-compatible device) is
        # rejected, not promoted.
        conflicts: list[dict[str, object]] = []
        for ref_id, claimed in evidence.items():
            if ref_id not in index:
                conflicts.append(
                    {
                        "ref_id": ref_id,
                        "claimed_device": claimed,
                        "computed_device": None,
                        "reason": "evidence has no type-compatible support to verify",
                    }
                )
            elif index[ref_id] != claimed:
                conflicts.append(
                    {
                        "ref_id": ref_id,
                        "claimed_device": claimed,
                        "computed_device": index[ref_id],
                        "reason": "evidence contradicts type-compatible support",
                    }
                )
        if conflicts:
            # Keep the original query result: a contradictory card must not erase
            # a support path that the source type and one-to-one rule already
            # establish.  The conflict is reported separately.
            rejections = rejections + tuple(conflicts)

        interpretations.append(
            Interpretation(rep, support, index, unresolved, retained, tuple(rejections))
        )
    interpretations.sort(key=lambda i: (not i.is_total, i.source_representation or ""))
    return interpretations


def build_current_index(
    refs: dict[str, HistoricalRef],
    devices: dict[str, Device],
    *,
    source_representation: SourceRepresentation | None = None,
    evidence: dict[str, str] | None = None,
) -> Interpretation:
    """Return the unique confirmed interpretation, or fail loudly."""
    found = candidate_interpretations(
        refs, devices, source_representation=source_representation, evidence=evidence
    )
    total = [i for i in found if i.is_total]
    if len(total) != 1:
        if not total:
            conflicts = [i for i in found if i.unresolved == () and i.rejected]
            if conflicts:
                raise ValueError(
                    "evidence conflicts with type-compatible support; "
                    f"rejected: {conflicts[0].rejected}"
                )
            raise ValueError("no legal one-to-one batch interpretation")
        raise ValueError("more than one total index remains")
    return total[0]


@dataclass
class Batch:
    """The legacy inventory, current registry, and their stored BSON originals."""

    name: str
    refs: dict[str, HistoricalRef]
    devices: dict[str, Device]
    originals: dict[str, bytes] = field(default_factory=dict)

    def device(self, device_id: str) -> Device:
        return self.devices[device_id]

    def enumerate(
        self,
        *,
        source_representation: SourceRepresentation | None = None,
        evidence: dict[str, str] | None = None,
    ) -> list[Interpretation]:
        return candidate_interpretations(
            self.refs,
            self.devices,
            source_representation=source_representation,
            evidence=evidence,
        )

    def confirmed(
        self,
        *,
        source_representation: SourceRepresentation | None = None,
        evidence: dict[str, str] | None = None,
    ) -> Interpretation:
        return build_current_index(
            self.refs,
            self.devices,
            source_representation=source_representation,
            evidence=evidence,
        )

    def indices(
        self,
        *,
        source_representation: SourceRepresentation | None = None,
        evidence: dict[str, str] | None = None,
    ) -> list[dict[str, str]]:
        """Distinct legal current indexes, ordered deterministically."""
        seen: dict[tuple[tuple[str, str], ...], dict[str, str]] = {}
        for interpretation in self.enumerate(
            source_representation=source_representation, evidence=evidence
        ):
            if interpretation.unresolved or interpretation.rejected:
                continue
            key = tuple(sorted(interpretation.index.items()))
            seen[key] = interpretation.index
        return [seen[key] for key in sorted(seen)]

    def read_origin(self, ref_id: str) -> object:
        """Decode the stored origin with this checkout's default options."""
        from bson import decode

        if ref_id not in self.originals:
            raise KeyError(f"{self.name}: no original bytes for {ref_id}")
        return decode(self.originals[ref_id])["origin"]
