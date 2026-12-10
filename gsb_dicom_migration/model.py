"""Domain model for the GSB-1109-63021 private-option migration scenario.

The vocabulary mirrors the task statement:

* 正式设备单 (:class:`DeviceSheet`) records, for every source value, the
  *real creator* declared by its own source file, the option meaning and the
  legacy option codes that are allowed to be written back.
* 段 (:class:`SegmentSpec`) carries the per-segment old-version control
  value and the approval set actually granted to that segment's old console.
* 授权版本 (:class:`AuthorizationVersion`) and the 签收方 wiring directive
  (:class:`WiringDirective`) encode the firmware-upgrade collision.
* :class:`RecordSpec` is one incoming fictional pixel-free DICOM original.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .tags import TagPath, path_from_json, path_to_json, tag_hex


class RecordRole(str, Enum):
    """How an archive record participates in the migration delivery."""

    PUBLISH = "publish"                # full two-export delivery scope
    BLOCKED_DELIVERY = "blocked_delivery"  # joint delivery gate blocks pair
    INSUFFICIENT_LICENSE = "insufficient_license"  # kept with original, no product
    UNTOUCHED = "untouched"             # unrelated device record, never rewritten
    REFERENCE = "reference"            # e.g. new-library occupancy sample


class ProductChannel(str, Enum):
    NEW = "new"
    LEGACY = "legacy"
    STANDALONE = "standalone"


class ProductStatus(str, Enum):
    PLANNED = "planned"
    BUILT = "built"
    VERIFIED = "verified"
    FAILED = "failed"


class MigrationState(str, Enum):
    MIGRATED = "MIGRATED"
    PARTIAL_SOURCE_KNOWN = "PARTIAL_SOURCE_KNOWN"
    BLOCKED_DELIVERY_CONFLICT = "BLOCKED_DELIVERY_CONFLICT"
    INSUFFICIENT_LICENSE = "INSUFFICIENT_LICENSE"
    UNTOUCHED = "UNTOUCHED"


@dataclass(frozen=True)
class SourceMapping:
    """One row of the official device sheet for one source value occurrence."""

    mapping_id: str
    record_id: str
    locator: TagPath
    vr: str
    source_code: int
    real_creator: str
    meaning: str
    new_tag: int
    new_value: str
    new_meaning: str
    writable_legacy: tuple[int, ...]
    source_tag_display: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "mapping_id": self.mapping_id,
            "record_id": self.record_id,
            "locator": path_to_json(self.locator),
            "vr": self.vr,
            "source_code": self.source_code,
            "real_creator": self.real_creator,
            "meaning": self.meaning,
            "new_tag": tag_hex(self.new_tag),
            "new_value": self.new_value,
            "new_meaning": self.new_meaning,
            "writable_legacy": list(self.writable_legacy),
            "source_tag_display": self.source_tag_display,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SourceMapping":
        from .tags import parse_tag

        return cls(
            mapping_id=raw["mapping_id"],
            record_id=raw["record_id"],
            locator=path_from_json(raw["locator"]),
            vr=raw["vr"],
            source_code=int(raw["source_code"]),
            real_creator=raw["real_creator"],
            meaning=raw["meaning"],
            new_tag=parse_tag(raw["new_tag"]),
            new_value=str(raw["new_value"]),
            new_meaning=raw["new_meaning"],
            writable_legacy=tuple(int(v) for v in raw["writable_legacy"]),
            source_tag_display=raw.get("source_tag_display", ""),
        )


@dataclass(frozen=True)
class ControlPolicyEntry:
    """Approval set granted by a segment's real old firmware/control version."""

    vendor: str
    control_value: str
    approved_codes: tuple[int, ...]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor,
            "control_value": self.control_value,
            "approved_codes": list(self.approved_codes),
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ControlPolicyEntry":
        return cls(
            vendor=raw["vendor"],
            control_value=raw["control_value"],
            approved_codes=tuple(int(v) for v in raw["approved_codes"]),
            note=raw.get("note", ""),
        )


@dataclass(frozen=True)
class SegmentSpec:
    """A device segment or accessory sub-segment inside a source record."""

    segment_id: str
    record_id: str
    kind: str                       # device | accessory | associated | vendor
    locator: TagPath                # old option code leaf
    control_locator: TagPath        # segment's own control value leaf
    control_vr: str
    vendor: str
    creator: str
    control_value: str              # expected bytes read from the source file
    approved_codes: tuple[int, ...] # true old-version approval (also in policy)
    physical_object_id: str | None = None
    delivery_id: str | None = None
    linkage: str | None = None      # duplicate_physical | associated_exclusive
    preferred_code: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "record_id": self.record_id,
            "kind": self.kind,
            "locator": path_to_json(self.locator),
            "control_locator": path_to_json(self.control_locator),
            "control_vr": self.control_vr,
            "vendor": self.vendor,
            "creator": self.creator,
            "control_value": self.control_value,
            "approved_codes": list(self.approved_codes),
            "physical_object_id": self.physical_object_id,
            "delivery_id": self.delivery_id,
            "linkage": self.linkage,
            "preferred_code": self.preferred_code,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SegmentSpec":
        return cls(
            segment_id=raw["segment_id"],
            record_id=raw["record_id"],
            kind=raw["kind"],
            locator=path_from_json(raw["locator"]),
            control_locator=path_from_json(raw["control_locator"]),
            control_vr=raw["control_vr"],
            vendor=raw["vendor"],
            creator=raw["creator"],
            control_value=raw["control_value"],
            approved_codes=tuple(int(v) for v in raw["approved_codes"]),
            physical_object_id=raw.get("physical_object_id"),
            delivery_id=raw.get("delivery_id"),
            linkage=raw.get("linkage"),
            preferred_code=raw.get("preferred_code"),
        )


@dataclass(frozen=True)
class AuthorizationVersion:
    """One firmware-era authorization version carried by the originals."""

    auth_id: str
    version: str
    firmware: str
    creator: str
    group: int
    slot: int
    token_locator: TagPath
    token_value: str
    role: str                       # legacy_colliding | current

    @property
    def position_key(self) -> tuple[int, int]:
        return (self.group, self.slot)

    def to_dict(self) -> dict[str, Any]:
        return {
            "auth_id": self.auth_id,
            "version": self.version,
            "firmware": self.firmware,
            "creator": self.creator,
            "group": f"{self.group:04X}",
            "slot": f"{self.slot:02X}",
            "token_locator": path_to_json(self.token_locator),
            "token_value": self.token_value,
            "role": self.role,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AuthorizationVersion":
        return cls(
            auth_id=raw["auth_id"],
            version=raw["version"],
            firmware=raw["firmware"],
            creator=raw["creator"],
            group=int(str(raw["group"]), 16),
            slot=int(str(raw["slot"]), 16),
            token_locator=path_from_json(raw["token_locator"]),
            token_value=raw["token_value"],
            role=raw["role"],
        )


@dataclass(frozen=True)
class LibraryPosition:
    """An occupied private creator position in the new firmware library."""

    group: int
    slot: int
    creator: str
    attribute_tag: int
    attribute_name: str
    owner: str

    @property
    def key(self) -> tuple[int, int]:
        return (self.group, self.slot)

    def to_dict(self) -> dict[str, Any]:
        return {
            "group": f"{self.group:04X}",
            "slot": f"{self.slot:02X}",
            "creator": self.creator,
            "attribute_tag": tag_hex(self.attribute_tag),
            "attribute_name": self.attribute_name,
            "owner": self.owner,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LibraryPosition":
        from .tags import parse_tag

        return cls(
            group=int(str(raw["group"]), 16),
            slot=int(str(raw["slot"]), 16),
            creator=raw["creator"],
            attribute_tag=parse_tag(raw["attribute_tag"]),
            attribute_name=raw["attribute_name"],
            owner=raw["owner"],
        )


@dataclass(frozen=True)
class WiringDirective:
    """The sign-off's sole authorised private location for the wiring."""

    directive_id: str
    signed_by: str
    colliding_group: int
    colliding_slot: int
    designated_group: int
    designated_slot: int
    wiring_tag: int
    wiring_vr: str
    wiring_value: str
    protected_tags: tuple[int, ...] = ()
    instruction: str = ""

    @property
    def colliding_key(self) -> tuple[int, int]:
        return (self.colliding_group, self.colliding_slot)

    @property
    def designated_key(self) -> tuple[int, int]:
        return (self.designated_group, self.designated_slot)

    def to_dict(self) -> dict[str, Any]:
        return {
            "directive_id": self.directive_id,
            "signed_by": self.signed_by,
            "colliding_group": f"{self.colliding_group:04X}",
            "colliding_slot": f"{self.colliding_slot:02X}",
            "designated_group": f"{self.designated_group:04X}",
            "designated_slot": f"{self.designated_slot:02X}",
            "wiring_tag": tag_hex(self.wiring_tag),
            "wiring_vr": self.wiring_vr,
            "wiring_value": self.wiring_value,
            "protected_tags": [tag_hex(t) for t in self.protected_tags],
            "instruction": self.instruction,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WiringDirective":
        from .tags import parse_tag

        return cls(
            directive_id=raw["directive_id"],
            signed_by=raw["signed_by"],
            colliding_group=int(str(raw["colliding_group"]), 16),
            colliding_slot=int(str(raw["colliding_slot"]), 16),
            designated_group=int(str(raw["designated_group"]), 16),
            designated_slot=int(str(raw["designated_slot"]), 16),
            wiring_tag=parse_tag(raw["wiring_tag"]),
            wiring_vr=raw["wiring_vr"],
            wiring_value=raw["wiring_value"],
            protected_tags=tuple(parse_tag(t) for t in raw.get("protected_tags", [])),
            instruction=raw.get("instruction", ""),
        )


@dataclass(frozen=True)
class RecordSpec:
    record_id: str
    file_name: str
    role: RecordRole
    device_model: str
    manufacturer: str
    expected_creators: tuple[str, ...]
    mapping_ids: tuple[str, ...] = ()
    segment_ids: tuple[str, ...] = ()
    license_sufficient: bool = True
    license_reason: str = ""
    wiring_required: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "file_name": self.file_name,
            "role": self.role.value,
            "device_model": self.device_model,
            "manufacturer": self.manufacturer,
            "expected_creators": list(self.expected_creators),
            "mapping_ids": list(self.mapping_ids),
            "segment_ids": list(self.segment_ids),
            "license_sufficient": self.license_sufficient,
            "license_reason": self.license_reason,
            "wiring_required": self.wiring_required,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RecordSpec":
        return cls(
            record_id=raw["record_id"],
            file_name=raw["file_name"],
            role=RecordRole(raw["role"]),
            device_model=raw["device_model"],
            manufacturer=raw["manufacturer"],
            expected_creators=tuple(raw["expected_creators"]),
            mapping_ids=tuple(raw.get("mapping_ids", [])),
            segment_ids=tuple(raw.get("segment_ids", [])),
            license_sufficient=bool(raw.get("license_sufficient", True)),
            license_reason=raw.get("license_reason", ""),
            wiring_required=bool(raw.get("wiring_required", False)),
            description=raw.get("description", ""),
        )


@dataclass
class ScenarioConfig:
    batch_id: str
    title: str
    new_standard: dict[str, Any]
    mappings: list[SourceMapping] = field(default_factory=list)
    control_policies: list[ControlPolicyEntry] = field(default_factory=list)
    segments: list[SegmentSpec] = field(default_factory=list)
    authorizations: list[AuthorizationVersion] = field(default_factory=list)
    library_positions: list[LibraryPosition] = field(default_factory=list)
    directive: WiringDirective | None = None
    records: list[RecordSpec] = field(default_factory=list)

    def mapping(self, mapping_id: str) -> SourceMapping:
        for item in self.mappings:
            if item.mapping_id == mapping_id:
                return item
        raise KeyError(f"Unknown mapping {mapping_id}")

    def segment(self, segment_id: str) -> SegmentSpec:
        for item in self.segments:
            if item.segment_id == segment_id:
                return item
        raise KeyError(f"Unknown segment {segment_id}")

    def record(self, record_id: str) -> RecordSpec:
        for item in self.records:
            if item.record_id == record_id:
                return item
        raise KeyError(f"Unknown record {record_id}")

    def mappings_for_record(self, record_id: str) -> list[SourceMapping]:
        return [m for m in self.mappings if m.record_id == record_id]

    def segments_for_record(self, record_id: str) -> list[SegmentSpec]:
        return [s for s in self.segments if s.record_id == record_id]

    def policy(self, vendor: str, control_value: str) -> ControlPolicyEntry:
        for entry in self.control_policies:
            if entry.vendor == vendor and entry.control_value == control_value:
                return entry
        raise KeyError(f"No control policy for {vendor}/{control_value}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "title": self.title,
            "new_standard": self.new_standard,
            "mappings": [m.to_dict() for m in self.mappings],
            "control_policies": [p.to_dict() for p in self.control_policies],
            "segments": [s.to_dict() for s in self.segments],
            "authorizations": [a.to_dict() for a in self.authorizations],
            "library_positions": [p.to_dict() for p in self.library_positions],
            "directive": self.directive.to_dict() if self.directive else None,
            "records": [r.to_dict() for r in self.records],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ScenarioConfig":
        directive_raw = raw.get("directive")
        return cls(
            batch_id=raw["batch_id"],
            title=raw.get("title", ""),
            new_standard=raw.get("new_standard", {}),
            mappings=[SourceMapping.from_dict(x) for x in raw.get("mappings", [])],
            control_policies=[
                ControlPolicyEntry.from_dict(x)
                for x in raw.get("control_policies", [])
            ],
            segments=[SegmentSpec.from_dict(x) for x in raw.get("segments", [])],
            authorizations=[
                AuthorizationVersion.from_dict(x)
                for x in raw.get("authorizations", [])
            ],
            library_positions=[
                LibraryPosition.from_dict(x) for x in raw.get("library_positions", [])
            ],
            directive=(
                WiringDirective.from_dict(directive_raw)
                if directive_raw
                else None
            ),
            records=[RecordSpec.from_dict(x) for x in raw.get("records", [])],
        )
