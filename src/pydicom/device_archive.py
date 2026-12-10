"""Versioned correction (erratum) archive for DICOM device records.

The module models a device archive that publishes a first report (the
baseline version) and afterwards receives partial correction documents
("errata").  Each erratum carries a registration number, the base report
version it was written against and stable device numbers that identify the
sequence items it concerns.

The rules implemented here mirror the archive workflow:

* An erratum only sends the DICOM attributes it corrects.  Attributes that
  are neither present in the document body nor listed on the signed clear
  receipt keep their original values.
* Tags listed on the clear receipt are explicitly removed from the target
  sequence item.
* Corrections are scoped by the stable device number of the sequence item,
  so two items that share a keyword or display the same configuration keep
  their own results.
* A device number that does not exist in the archive cannot be updated.
* A late erratum carrying values that have already been confirmed by a
  later accepted correction is rejected as stale; the rejection record links
  back to the registration number of the document that confirmed the
  current values.
* Delivering the same erratum again is idempotent.  Published versions are
  immutable snapshots and can be rebuilt from the original documents by
  replaying them in order.  Checkpoints make a breakpoint re-delivery yield
  the same latest export as an uninterrupted delivery.
* An old revision of a document whose base version has not arrived yet is
  held for verification; revisions of the same registration that already
  exist in published versions remain queryable.

The core works on JSON-safe plain data (tag keys are eight-hex-character
strings such as ``"00080070"``).  :func:`dataset_to_state` and
:func:`state_to_dataset` bridge the model to :class:`pydicom.Dataset`
objects using ``DeviceSequence`` (0050,0010) items keyed by ``DeviceID``
(0018,1003) by default.

Quick start::

    archive = DeviceArchive(baseline={"devices": [
        {"device_id": "DEV-1", "attributes": {"00181003": "DEV-1",
                                              "00081010": "STATION-1"}}]})
    receipt = archive.receive({
        "registration_number": "REG-001", "base_version": "1",
        "items": [{"device_id": "DEV-1",
                   "values": {"00080070": "Manufacturer Co"},
                   "clear_tags": ["00081010"]}]})
    archive.latest_state()          # merged export; StationName removed
    archive.find_rejection("REG-OLD")  # audit link to a rejected old erratum
    archive.reopen("1")             # rebuild a published version from originals

The same workflow is available as a JSON job CLI:
``python -m pydicom.device_archive run job.json -o export.json`` and as a
runnable story: ``python -m pydicom.device_archive demo``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Literal, overload
from collections.abc import Iterable, Mapping, Sequence as TypingSequence

from pydicom.datadict import dictionary_VR, tag_for_keyword
from pydicom.dataset import Dataset
from pydicom.multival import MultiValue
from pydicom.sequence import Sequence
from pydicom.tag import BaseTag, Tag

DEFAULT_SEQUENCE_TAG = "00500010"
DEFAULT_DEVICE_ID_TAG = "00181003"
DEFAULT_INITIAL_VERSION = "1"
DEFAULT_BASELINE_NUMBER = "BASELINE"

_TAG_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
_MISSING = object()


class ArchiveError(Exception):
    """Base class for device archive errors."""


class InvalidErratum(ArchiveError):
    """An erratum is missing required identifying information."""


class UnknownDeviceError(ArchiveError):
    """A correction references a device number that does not exist."""

    def __init__(self, message: str, receipt: Receipt | None = None) -> None:
        super().__init__(message)
        self.receipt = receipt


class DeliveryStatus(str, Enum):
    """Lifecycle status of one erratum delivery."""

    APPLIED = "applied"
    APPLIED_WITH_ISSUES = "applied_with_issues"
    NO_OP = "no_op"
    DUPLICATE = "duplicate"
    PENDING_BASE = "pending_base"
    REJECTED_STALE = "rejected_stale"
    REJECTED_UNKNOWN_DEVICE = "rejected_unknown_device"
    REJECTED = "rejected"


Status = DeliveryStatus


def version_key(version: Any) -> str:
    """Normalize a version identifier for dictionary lookups."""

    return str(version)


def normalize_tag(tag: Any) -> str:
    """Normalize a DICOM tag to its canonical ``GGGGEEEE`` string form.

    Accepts a :class:`pydicom.tag.Tag`, an integer, a ``(group, element)``
    pair, strings such as ``"00080070"``, ``"(0008,0070)"``,
    ``"0008,0070"``, ``"0x00080070"`` or a DICOM keyword such as
    ``"Manufacturer"``.
    """

    if isinstance(tag, BaseTag):
        group, element = tag.group, tag.element
    elif isinstance(tag, bool):
        raise TypeError(f"not a valid DICOM tag: {tag!r}")
    elif isinstance(tag, int):
        group = (tag >> 16) & 0xFFFF
        element = tag & 0xFFFF
    elif isinstance(tag, tuple) and len(tag) == 2:
        group, element = int(tag[0]), int(tag[1])
    elif isinstance(tag, list) and len(tag) == 2:
        group, element = int(tag[0]), int(tag[1])
    elif isinstance(tag, str):
        text = tag.strip()
        if text.startswith("(") and text.endswith(")"):
            inner = text[1:-1].replace(" ", "")
            group_text, element_text = inner.split(",", 1)
            group, element = int(group_text, 16), int(element_text, 16)
        elif "," in text:
            group_text, element_text = text.replace(" ", "").split(",", 1)
            group, element = int(group_text, 16), int(element_text, 16)
        elif text.lower().startswith("0x"):
            value = int(text, 16)
            group, element = (value >> 16) & 0xFFFF, value & 0xFFFF
        elif _TAG_RE.fullmatch(text):
            value = int(text, 16)
            group, element = (value >> 16) & 0xFFFF, value & 0xFFFF
        else:
            resolved = tag_for_keyword(text)
            if resolved is None:
                raise ValueError(f"unknown DICOM tag or keyword: {tag!r}")
            group, element = (resolved >> 16) & 0xFFFF, resolved & 0xFFFF
    else:
        raise TypeError(f"not a valid DICOM tag: {tag!r}")

    if not 0 <= group <= 0xFFFF or not 0 <= element <= 0xFFFF:
        raise ValueError(f"DICOM tag components out of range: {tag!r}")
    return f"{group:04X}{element:04X}"


def tag_pair(tag: Any) -> tuple[int, int]:
    key = normalize_tag(tag)
    return int(key[:4], 16), int(key[4:], 16)


def tag_label(tag: Any) -> str:
    """Return a human readable tag label, including the keyword when known."""

    key = normalize_tag(tag)
    group, element = tag_pair(key)
    label = f"({group:04X},{element:04X})"
    keyword = None
    try:
        from pydicom.datadict import keyword_for_tag

        keyword = keyword_for_tag(Tag(group, element))
    except Exception:
        keyword = None
    return f"{label} {keyword}" if keyword else label


def to_pydicom_tag(tag: Any) -> BaseTag:
    group, element = tag_pair(tag)
    return Tag(group, element)


def values_equal(left: Any, right: Any) -> bool:
    """Structural equality that normalizes DICOM multi-value containers."""

    if isinstance(left, (list, tuple, MultiValue)) and isinstance(
        right, (list, tuple, MultiValue)
    ):
        left_items = list(left)
        right_items = list(right)
        return len(left_items) == len(right_items) and all(
            values_equal(a, b) for a, b in zip(left_items, right_items)
        )
    if isinstance(left, MultiValue):
        left = list(left)
    if isinstance(right, MultiValue):
        right = list(right)
    return bool(left == right)


def _first_key(
    data: Mapping[str, Any], aliases: Iterable[str], default: Any = None
) -> Any:
    for alias in aliases:
        if alias in data and data[alias] is not None:
            return data[alias]
    return default


_DOC_REGISTRATION_ALIASES = (
    "registration_number",
    "registration",
    "registration_no",
    "register_number",
    "record_number",
    "document_number",
    "doc_number",
    "doc_id",
    "document_id",
    "registrationNumber",
    "documentNumber",
    "件号",
    "登记号",
    "登记编号",
    "登记号码",
    "注册号",
)
_DOC_REVISION_ALIASES = (
    "revision",
    "rev",
    "revision_number",
    "document_revision",
    "revisionNumber",
    "修订号",
    "修订",
    "版本修订",
)
_DOC_BASE_ALIASES = (
    "base_version",
    "base",
    "target_version",
    "base_report_version",
    "source_version",
    "baseVersion",
    "基础版本",
    "基版",
    "基础报告版本",
    "针对基础版本",
    "目标版本",
)
_DOC_ITEMS_ALIASES = (
    "items",
    "item_corrections",
    "corrections",
    "sequence_items",
    "sequences",
    "entries",
    "item_list",
    "sequence",
    "序列项",
    "序列",
    "设备项",
    "条目",
)
_ITEM_DEVICE_ALIASES = (
    "device_id",
    "device_number",
    "device_no",
    "device_identifier",
    "stable_device_id",
    "device_uid",
    "deviceId",
    "deviceNumber",
    "设备编号",
    "设备号",
    "设备标识",
    "序列项设备编号",
    "稳定设备编号",
    "稳定的序列项设备编号",
)
_ITEM_VALUES_ALIASES = (
    "values",
    "attributes",
    "changes",
    "body",
    "payload",
    "tags",
    "updates",
    "corrections",
    "正文",
    "属性",
    "属性值",
    "标签",
    "标签值",
    "更正内容",
    "修改内容",
)
_ITEM_CLEAR_ALIASES = (
    "clear_tags",
    "cleared_tags",
    "clear_tag_numbers",
    "cleared_tag_numbers",
    "clears",
    "clear",
    "deletions",
    "deleted_tags",
    "clear_receipt",
    "clear_list",
    "clear_receipt_tags",
    "clearReceipt",
    "清除",
    "清除属性号",
    "清除属性",
    "清除清单",
    "清除签收",
    "签收清除",
    "删除属性",
    "删除标签",
    "清除标签",
)
_TAG_VALUE_ALIASES = ("value", "val", "values", "值", "属性值")
_TAG_NUMBER_ALIASES = (
    "tag",
    "tag_number",
    "tag_key",
    "tag_id",
    "attribute_tag",
    "attribute_number",
    "element",
    "tagNumber",
    "属性号",
    "标签号",
    "标签",
    "属性标签",
)


def _coerce_tag_map(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        result: dict[str, Any] = {}
        for key, value in raw.items():
            tag = normalize_tag(key)
            if isinstance(value, Mapping) and any(
                alias in value for alias in _TAG_VALUE_ALIASES
            ):
                value = _first_key(value, _TAG_VALUE_ALIASES)
            result[tag] = value
        return result
    if isinstance(raw, TypingSequence) and not isinstance(raw, (str, bytes)):
        result = {}
        for entry in raw:
            if isinstance(entry, Mapping):
                tag_raw = _first_key(entry, _TAG_NUMBER_ALIASES)
                if tag_raw is None:
                    raise ValueError(f"tag entry without a tag number: {entry!r}")
                value = _first_key(entry, _TAG_VALUE_ALIASES)
            elif isinstance(entry, tuple) and len(entry) == 2:
                tag_raw, value = entry
            elif isinstance(entry, list) and len(entry) == 2:
                tag_raw, value = entry
            else:
                raise ValueError(f"unsupported tag/value entry: {entry!r}")
            result[normalize_tag(tag_raw)] = value
        return result
    raise TypeError(f"cannot interpret tag values: {raw!r}")


def _coerce_tag_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (str, int, BaseTag, tuple)):
        return [normalize_tag(raw)]
    if isinstance(raw, TypingSequence):
        result = []
        for entry in raw:
            if isinstance(entry, Mapping):
                tag_raw = _first_key(entry, _TAG_NUMBER_ALIASES)
                if tag_raw is None:
                    raise ValueError(f"clear entry without a tag number: {entry!r}")
                result.append(normalize_tag(tag_raw))
            else:
                result.append(normalize_tag(entry))
        return result
    raise TypeError(f"cannot interpret clear tag list: {raw!r}")


@dataclass
class DeviceItem:
    """One sequence item, identified by its stable device number."""

    device_id: str
    attributes: dict[str, Any] = field(default_factory=dict)
    label: str | None = None

    def clone(self) -> DeviceItem:
        return DeviceItem(
            device_id=self.device_id,
            attributes=copy_deep(self.attributes),
            label=self.label,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "label": self.label,
            "attributes": copy_deep(self.attributes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeviceItem:
        device_id = _first_key(data, _ITEM_DEVICE_ALIASES)
        if device_id is None:
            raise InvalidErratum(
                f"sequence item missing stable device number: {data!r}"
            )
        attributes = _coerce_tag_map(_first_key(data, _ITEM_VALUES_ALIASES, default={}))
        for key, value in data.items():
            try:
                tag = normalize_tag(key)
            except (ValueError, TypeError):
                continue
            if tag not in attributes:
                attributes[tag] = value
        return cls(
            device_id=str(device_id),
            attributes=attributes,
            label=_first_key(data, ("label", "name", "名称", "设备名称")),
        )


def copy_deep(value: Any) -> Any:
    """Deep copy helper that tolerates pydicom value containers."""

    if isinstance(value, MultiValue):
        return list(value)
    return (
        json.loads(json.dumps(value, default=_json_default))
        if _is_jsonable(value)
        else _deep_copy(value)
    )


def _deep_copy(value: Any) -> Any:
    import copy

    return copy.deepcopy(value)


def _is_jsonable(value: Any) -> bool:
    if value is None or isinstance(value, (str, bool, int, float)):
        return True
    if isinstance(value, Mapping):
        return all(_is_jsonable(k) and _is_jsonable(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(_is_jsonable(v) for v in value)
    if isinstance(value, MultiValue):
        return all(_is_jsonable(v) for v in value)
    return False


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseTag):
        return normalize_tag(value)
    if isinstance(value, MultiValue):
        return list(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


@dataclass
class ArchiveState:
    """Immutable-in-practice snapshot of the archive contents."""

    devices: dict[str, DeviceItem] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    attributes: dict[str, Any] = field(default_factory=dict)

    def clone(self) -> ArchiveState:
        return ArchiveState(
            devices={key: item.clone() for key, item in self.devices.items()},
            order=list(self.order),
            attributes=copy_deep(self.attributes),
        )

    def device(self, device_id: str) -> DeviceItem:
        return self.devices[device_id]

    def to_dict(self) -> dict[str, Any]:
        return {
            "devices": [self.devices[device_id].to_dict() for device_id in self.order],
            "attributes": copy_deep(self.attributes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ArchiveState:
        if isinstance(data, ArchiveState):
            return data.clone()
        raw_devices = _first_key(
            data,
            (
                "devices",
                "items",
                "sequence_items",
                "sequence",
                "entries",
                "设备",
                "序列项",
            ),
            default=[],
        )
        state = cls()
        if isinstance(raw_devices, Mapping):
            raw_devices = list(raw_devices.values())
        for raw_item in raw_devices or []:
            item = DeviceItem.from_dict(raw_item)
            if item.device_id in state.devices:
                raise ArchiveError(
                    f"duplicate stable device number: {item.device_id!r}"
                )
            state.devices[item.device_id] = item
            state.order.append(item.device_id)
        root_attributes = _first_key(
            data, ("attributes", "tags", "root_attributes", "属性"), default={}
        )
        state.attributes = _coerce_tag_map(root_attributes)
        for key, value in data.items():
            try:
                tag = normalize_tag(key)
            except (ValueError, TypeError):
                continue
            state.attributes.setdefault(tag, value)
        return state


@dataclass
class ItemCorrection:
    """Partial correction targeted at one stable sequence item."""

    device_id: str
    values: dict[str, Any] = field(default_factory=dict)
    clear_tags: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ItemCorrection:
        device_id = _first_key(data, _ITEM_DEVICE_ALIASES)
        if device_id is None:
            raise InvalidErratum(f"correction item missing device number: {data!r}")
        return cls(
            device_id=str(device_id),
            values=_coerce_tag_map(_first_key(data, _ITEM_VALUES_ALIASES, default={})),
            clear_tags=_coerce_tag_list(_first_key(data, _ITEM_CLEAR_ALIASES)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "values": copy_deep(self.values),
            "clear_tags": list(self.clear_tags),
        }


@dataclass
class Erratum:
    """One correction document (erratum) with its registration metadata."""

    registration_number: str
    base_version: Any
    items: list[ItemCorrection] = field(default_factory=list)
    revision: Any = 1
    received_at: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.registration_number is None or str(self.registration_number) == "":
            raise InvalidErratum("erratum requires a registration number (登记号)")
        if self.base_version is None or str(self.base_version) == "":
            raise InvalidErratum(
                f"erratum {self.registration_number!r} requires a base version"
            )
        if not self.items:
            raise InvalidErratum(
                f"erratum {self.registration_number!r} contains no "
                "sequence item corrections"
            )
        self.registration_number = str(self.registration_number)
        self.items = [
            item if isinstance(item, ItemCorrection) else ItemCorrection.from_dict(item)
            for item in self.items
        ]

    @property
    def document_number(self) -> str:
        """Alias for the registration number (件号)."""

        return self.registration_number

    @classmethod
    def coerce(cls, document: Erratum | Mapping[str, Any]) -> Erratum:
        if isinstance(document, Erratum):
            return document
        return cls.from_dict(document)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Erratum:
        registration = _first_key(data, _DOC_REGISTRATION_ALIASES)
        base_version = _first_key(data, _DOC_BASE_ALIASES)
        revision = _first_key(data, _DOC_REVISION_ALIASES, default=1)
        raw_items = _first_key(data, _DOC_ITEMS_ALIASES)
        items: list[ItemCorrection] = []
        if raw_items:
            if isinstance(raw_items, Mapping):
                raw_items = list(raw_items.values())
            for raw_item in raw_items:
                if isinstance(raw_item, ItemCorrection):
                    items.append(raw_item)
                else:
                    items.append(ItemCorrection.from_dict(raw_item))
        elif _first_key(data, _ITEM_DEVICE_ALIASES) is not None:
            items.append(ItemCorrection.from_dict(data))
        metadata = _first_key(
            data, ("metadata", "meta", "extra", "附加信息"), default={}
        )
        return cls(
            registration_number=registration,
            base_version=base_version,
            items=items,
            revision=revision if revision is not None else 1,
            received_at=_first_key(
                data,
                ("received_at", "received", "arrived_at", "delivery_time", "收件时间"),
            ),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "registration_number": self.registration_number,
            "revision": self.revision,
            "base_version": self.base_version,
            "received_at": self.received_at,
            "metadata": copy_deep(self.metadata),
            "items": [item.to_dict() for item in self.items],
        }


@dataclass
class Issue:
    code: str
    message: str
    device_id: str | None = None
    tag: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "device_id": self.device_id,
            "tag": self.tag,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Issue:
        return cls(
            code=data["code"],
            message=data.get("message", ""),
            device_id=data.get("device_id"),
            tag=data.get("tag"),
        )


@dataclass
class TagChange:
    device_id: str
    tag: str
    action: str
    old_value: Any = None
    new_value: Any = None
    source: str = ""
    effective: bool = True
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "tag": self.tag,
            "action": self.action,
            "old_value": copy_deep(self.old_value),
            "new_value": copy_deep(self.new_value),
            "source": self.source,
            "effective": self.effective,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TagChange:
        return cls(
            device_id=data["device_id"],
            tag=data["tag"],
            action=data["action"],
            old_value=data.get("old_value"),
            new_value=data.get("new_value"),
            source=data.get("source", ""),
            effective=data.get("effective", True),
            reason=data.get("reason"),
        )


@dataclass
class ItemReceipt:
    device_id: str
    found: bool
    changes: list[TagChange] = field(default_factory=list)
    skipped: list[TagChange] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def applied_count(self) -> int:
        return sum(1 for change in self.changes if change.effective)

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "found": self.found,
            "changes": [change.to_dict() for change in self.changes],
            "skipped": [change.to_dict() for change in self.skipped],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ItemReceipt:
        return cls(
            device_id=data["device_id"],
            found=data.get("found", True),
            changes=[TagChange.from_dict(item) for item in data.get("changes", [])],
            skipped=[TagChange.from_dict(item) for item in data.get("skipped", [])],
            issues=[Issue.from_dict(item) for item in data.get("issues", [])],
        )


@dataclass
class Receipt:
    registration_number: str
    revision: Any
    base_version: Any
    status: DeliveryStatus
    sequence: int
    version_id: str | None = None
    items: list[ItemReceipt] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    superseded_by: list[str] = field(default_factory=list)
    duplicate_of: int | None = None

    @property
    def accepted(self) -> bool:
        return self.status in (
            DeliveryStatus.APPLIED,
            DeliveryStatus.APPLIED_WITH_ISSUES,
            DeliveryStatus.NO_OP,
            DeliveryStatus.DUPLICATE,
        )

    @property
    def applied_changes(self) -> list[TagChange]:
        return [
            change for item in self.items for change in item.changes if change.effective
        ]

    @property
    def cleared_tags(self) -> list[TagChange]:
        return [change for change in self.applied_changes if change.action == "clear"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "registration_number": self.registration_number,
            "revision": self.revision,
            "base_version": self.base_version,
            "status": self.status.value
            if isinstance(self.status, DeliveryStatus)
            else self.status,
            "sequence": self.sequence,
            "version_id": self.version_id,
            "duplicate_of": self.duplicate_of,
            "reasons": list(self.reasons),
            "superseded_by": list(self.superseded_by),
            "issues": [issue.to_dict() for issue in self.issues],
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Receipt:
        status = data["status"]
        return cls(
            registration_number=data["registration_number"],
            revision=data.get("revision", 1),
            base_version=data.get("base_version"),
            status=DeliveryStatus(status),
            sequence=data["sequence"],
            version_id=data.get("version_id"),
            duplicate_of=data.get("duplicate_of"),
            reasons=list(data.get("reasons", [])),
            superseded_by=list(data.get("superseded_by", [])),
            issues=[Issue.from_dict(item) for item in data.get("issues", [])],
            items=[ItemReceipt.from_dict(item) for item in data.get("items", [])],
        )


@dataclass
class RejectionRecord:
    """Audit record for a document that could not be applied."""

    registration_number: str
    revision: Any
    kind: str
    reasons: list[str]
    rejected_by: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    sequence: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "registration_number": self.registration_number,
            "revision": self.revision,
            "kind": self.kind,
            "reasons": list(self.reasons),
            "rejected_by": list(self.rejected_by),
            "detail": copy_deep(self.detail),
            "sequence": self.sequence,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RejectionRecord:
        return cls(
            registration_number=data["registration_number"],
            revision=data.get("revision", 1),
            kind=data["kind"],
            reasons=list(data.get("reasons", [])),
            rejected_by=list(data.get("rejected_by", [])),
            detail=data.get("detail", {}),
            sequence=data.get("sequence", 0),
        )


@dataclass
class HoldRecord:
    """A document held because its base version has not arrived yet."""

    registration_number: str
    revision: Any
    base_version: Any
    sequence: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "registration_number": self.registration_number,
            "revision": self.revision,
            "base_version": self.base_version,
            "sequence": self.sequence,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HoldRecord:
        return cls(
            registration_number=data["registration_number"],
            revision=data.get("revision", 1),
            base_version=data.get("base_version"),
            sequence=data.get("sequence", 0),
        )


@dataclass
class ProvenanceEntry:
    device_id: str
    tag: str
    action: str
    value: Any
    old_value: Any
    source: str
    version_id: str
    sequence: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "tag": self.tag,
            "action": self.action,
            "value": copy_deep(self.value),
            "old_value": copy_deep(self.old_value),
            "source": self.source,
            "version_id": self.version_id,
            "sequence": self.sequence,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProvenanceEntry:
        return cls(
            device_id=data["device_id"],
            tag=data["tag"],
            action=data["action"],
            value=data.get("value"),
            old_value=data.get("old_value"),
            source=data.get("source", ""),
            version_id=data.get("version_id", ""),
            sequence=data.get("sequence", 0),
        )


@dataclass
class VersionRecord:
    id: str
    parent_id: str | None
    kind: str
    source: str | None
    state: ArchiveState
    index: int
    document_key: tuple[str, str] | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "version": self.id,
            "parent_version": self.parent_id,
            "kind": self.kind,
            "source": self.source,
            "index": self.index,
            "document": list(self.document_key) if self.document_key else None,
            "devices": list(self.state.order),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent_id": self.parent_id,
            "kind": self.kind,
            "source": self.source,
            "index": self.index,
            "document_key": list(self.document_key) if self.document_key else None,
            "state": self.state.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VersionRecord:
        key = data.get("document_key")
        return cls(
            id=data["id"],
            parent_id=data.get("parent_id"),
            kind=data.get("kind", "published"),
            source=data.get("source"),
            state=ArchiveState.from_dict(data["state"]),
            index=data.get("index", 0),
            document_key=tuple(key) if key else None,
        )


def merge_item_attributes(
    attributes: Mapping[str, Any], correction: ItemCorrection
) -> tuple[dict[str, Any], list[TagChange], list[TagChange]]:
    """Merge one item correction into an attribute mapping.

    Returns the new attribute mapping, the effective changes and the
    skipped (unchanged or already-absent) changes.  Tags absent from both
    the body and the clear receipt are untouched.  When a tag appears in
    both the body and the signed clear list, the explicit clear wins.
    """

    merged = dict(attributes)
    changes: list[TagChange] = []
    skipped: list[TagChange] = []
    clear_set = set(correction.clear_tags)

    for tag, new_value in correction.values.items():
        if tag in clear_set:
            continue
        old_value = merged.get(tag, _MISSING)
        if old_value is not _MISSING and values_equal(old_value, new_value):
            skipped.append(
                TagChange(
                    device_id=correction.device_id,
                    tag=tag,
                    action="set",
                    old_value=old_value,
                    new_value=new_value,
                    effective=False,
                    reason="unchanged",
                )
            )
            continue
        changes.append(
            TagChange(
                device_id=correction.device_id,
                tag=tag,
                action="set",
                old_value=None if old_value is _MISSING else old_value,
                new_value=new_value,
            )
        )
        merged[tag] = new_value

    for tag in correction.clear_tags:
        old_value = merged.get(tag, _MISSING)
        if old_value is _MISSING:
            skipped.append(
                TagChange(
                    device_id=correction.device_id,
                    tag=tag,
                    action="clear",
                    old_value=None,
                    new_value=None,
                    effective=False,
                    reason="already_absent",
                )
            )
            continue
        changes.append(
            TagChange(
                device_id=correction.device_id,
                tag=tag,
                action="clear",
                old_value=old_value,
                new_value=None,
            )
        )
        del merged[tag]

    return merged, changes, skipped


def apply_changes(
    attributes: Mapping[str, Any], changes: Iterable[TagChange]
) -> dict[str, Any]:
    """Apply accepted changes to a fresh attribute mapping."""

    merged = dict(attributes)
    for change in changes:
        if change.action == "set":
            merged[change.tag] = change.new_value
        elif change.action == "clear":
            merged.pop(change.tag, None)
    return merged


class DeviceArchive:
    """Stateful versioned archive that receives and folds errata."""

    def __init__(
        self,
        baseline: ArchiveState | Mapping[str, Any] | Dataset | None = None,
        *,
        initial_version: Any = DEFAULT_INITIAL_VERSION,
        baseline_number: str = DEFAULT_BASELINE_NUMBER,
        device_id_tag: Any = DEFAULT_DEVICE_ID_TAG,
        sequence_tag: Any = DEFAULT_SEQUENCE_TAG,
        strict: bool = False,
    ) -> None:
        self.device_id_tag = normalize_tag(device_id_tag)
        self.sequence_tag = normalize_tag(sequence_tag)
        self.strict = bool(strict)
        self.baseline_number = str(baseline_number)
        self.initial_version = version_key(initial_version)

        if isinstance(baseline, Dataset):
            state = dataset_to_state(
                baseline,
                sequence_tag=self.sequence_tag,
                device_id_tag=self.device_id_tag,
            )
        elif baseline is None:
            state = ArchiveState()
        elif isinstance(baseline, ArchiveState):
            state = baseline.clone()
        else:
            state = ArchiveState.from_dict(baseline)

        self._state = state
        self._versions: list[VersionRecord] = []
        self._version_index: dict[str, VersionRecord] = {}
        self._documents: dict[tuple[str, str], Erratum] = {}
        self._arrival_order: list[tuple[str, str]] = []
        self._receipts: list[Receipt] = []
        self._receipt_by_key: dict[tuple[str, str], Receipt] = {}
        self._rejections: list[RejectionRecord] = []
        self._holds: list[HoldRecord] = []
        self._pending: list[Erratum] = []
        self._pending_keys: set[tuple[str, str]] = set()
        self._provenance: list[ProvenanceEntry] = []
        self._sequence = 0

        self._add_version(
            self.initial_version,
            parent_id=None,
            kind="baseline",
            source=self.baseline_number,
            state=state.clone(),
        )
        for device in state.devices.values():
            for tag, value in device.attributes.items():
                self._provenance.append(
                    ProvenanceEntry(
                        device_id=device.device_id,
                        tag=tag,
                        action="set",
                        value=copy_deep(value),
                        old_value=None,
                        source=self.baseline_number,
                        version_id=self.initial_version,
                        sequence=0,
                    )
                )

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def _add_version(
        self,
        version_id: str,
        *,
        parent_id: str | None,
        kind: str,
        source: str | None,
        state: ArchiveState,
        document_key: tuple[str, str] | None = None,
    ) -> VersionRecord:
        if version_id in self._version_index:
            raise ArchiveError(f"duplicate archive version: {version_id!r}")
        record = VersionRecord(
            id=version_id,
            parent_id=parent_id,
            kind=kind,
            source=source,
            state=state.clone(),
            index=len(self._versions),
            document_key=document_key,
        )
        self._versions.append(record)
        self._version_index[version_id] = record
        return record

    @classmethod
    def replay(
        cls,
        baseline: Any,
        documents: Iterable[Erratum | Mapping[str, Any]],
        **kwargs: Any,
    ) -> DeviceArchive:
        """Build an archive and deliver every document in order."""

        archive = cls(baseline=baseline, **kwargs)
        for document in documents:
            archive.receive(document)
        return archive

    @classmethod
    def from_checkpoint(cls, checkpoint: Mapping[str, Any]) -> DeviceArchive:
        """Restore an archive from :meth:`checkpoint` JSON-safe data."""

        archive = cls.__new__(cls)
        archive.device_id_tag = checkpoint.get("device_id_tag", DEFAULT_DEVICE_ID_TAG)
        archive.sequence_tag = checkpoint.get("sequence_tag", DEFAULT_SEQUENCE_TAG)
        archive.strict = bool(checkpoint.get("strict", False))
        archive.baseline_number = checkpoint.get(
            "baseline_number", DEFAULT_BASELINE_NUMBER
        )
        archive.initial_version = checkpoint.get(
            "initial_version", DEFAULT_INITIAL_VERSION
        )
        archive._state = ArchiveState.from_dict(checkpoint["state"])
        archive._versions = [
            VersionRecord.from_dict(item) for item in checkpoint.get("versions", [])
        ]
        archive._version_index = {record.id: record for record in archive._versions}
        archive._documents = {
            (
                doc["registration_number"],
                str(doc.get("revision", 1)),
            ): Erratum.from_dict(doc)
            for doc in checkpoint.get("documents", [])
        }
        archive._arrival_order = [
            (reg, rev) for reg, rev in checkpoint.get("arrival_order", [])
        ]
        archive._receipts = [
            Receipt.from_dict(item) for item in checkpoint.get("receipts", [])
        ]
        archive._receipt_by_key = {
            (receipt.registration_number, str(receipt.revision)): receipt
            for receipt in archive._receipts
            if receipt.status
            not in (DeliveryStatus.DUPLICATE, DeliveryStatus.PENDING_BASE)
        }
        archive._rejections = [
            RejectionRecord.from_dict(item) for item in checkpoint.get("rejections", [])
        ]
        archive._holds = [
            HoldRecord.from_dict(item) for item in checkpoint.get("holds", [])
        ]
        archive._pending = [
            Erratum.from_dict(item) for item in checkpoint.get("pending", [])
        ]
        archive._pending_keys = {
            (doc.registration_number, str(doc.revision)) for doc in archive._pending
        }
        archive._provenance = [
            ProvenanceEntry.from_dict(item) for item in checkpoint.get("provenance", [])
        ]
        archive._sequence = int(checkpoint.get("sequence", len(archive._receipts)))
        return archive

    def checkpoint(self) -> dict[str, Any]:
        """Return a JSON-serializable checkpoint of the full ledger."""

        return self.to_dict()

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": "gsb-device-archive/1",
            "device_id_tag": self.device_id_tag,
            "sequence_tag": self.sequence_tag,
            "strict": self.strict,
            "baseline_number": self.baseline_number,
            "initial_version": self.initial_version,
            "state": self._state.to_dict(),
            "versions": [record.to_dict() for record in self._versions],
            "documents": [
                self._documents[key].to_dict() for key in self._arrival_order
            ],
            "arrival_order": [list(key) for key in self._arrival_order],
            "receipts": [receipt.to_dict() for receipt in self._receipts],
            "rejections": [record.to_dict() for record in self._rejections],
            "holds": [record.to_dict() for record in self._holds],
            "pending": [doc.to_dict() for doc in self._pending],
            "provenance": [entry.to_dict() for entry in self._provenance],
            "sequence": self._sequence,
        }

    def save_json(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2)

    @classmethod
    def load_json(cls, path: str) -> DeviceArchive:
        with open(path, encoding="utf-8") as handle:
            return cls.from_checkpoint(json.load(handle))

    def add_base_version(
        self,
        version_id: Any,
        baseline: ArchiveState | Mapping[str, Any] | Dataset,
        *,
        source: str | None = None,
    ) -> list[Receipt]:
        """Register a base report version that has just arrived.

        This unblocks old revisions held for verification whose base
        version points at ``version_id``.
        """

        key = version_key(version_id)
        if key not in self._version_index:
            if isinstance(baseline, Dataset):
                state = dataset_to_state(
                    baseline,
                    sequence_tag=self.sequence_tag,
                    device_id_tag=self.device_id_tag,
                )
            elif isinstance(baseline, ArchiveState):
                state = baseline.clone()
            else:
                state = ArchiveState.from_dict(baseline)
            self._add_version(
                key,
                parent_id=None,
                kind="base",
                source=source or f"base:{key}",
                state=state,
            )
        return self.process_pending()

    def process_pending(self) -> list[Receipt]:
        """Process held documents whose base versions are now known."""

        produced: list[Receipt] = []
        progressed = True
        while progressed:
            progressed = False
            for document in list(self._pending):
                key = (document.registration_number, str(document.revision))
                if version_key(document.base_version) in self._version_index:
                    self._pending.remove(document)
                    self._pending_keys.discard(key)
                    produced.append(self._process(document))
                    progressed = True
                    break
        return produced

    def receive(
        self,
        document: Erratum | Mapping[str, Any],
        *,
        version_id: Any = None,
    ) -> Receipt:
        """Deliver one erratum and return its delivery receipt."""

        erratum = Erratum.coerce(document)
        key = (erratum.registration_number, str(erratum.revision))

        if key in self._receipt_by_key:
            prior = self._receipt_by_key[key]
            sequence = self._next_sequence()
            receipt = Receipt(
                registration_number=erratum.registration_number,
                revision=erratum.revision,
                base_version=erratum.base_version,
                status=DeliveryStatus.DUPLICATE,
                sequence=sequence,
                version_id=prior.version_id,
                duplicate_of=prior.sequence,
                reasons=[
                    f"duplicate delivery of {erratum.registration_number} "
                    f"revision {erratum.revision}; original receipt "
                    f"#{prior.sequence} is authoritative"
                ],
            )
            self._receipts.append(receipt)
            return receipt

        if key in self._pending_keys:
            sequence = self._next_sequence()
            receipt = Receipt(
                registration_number=erratum.registration_number,
                revision=erratum.revision,
                base_version=erratum.base_version,
                status=DeliveryStatus.PENDING_BASE,
                sequence=sequence,
                reasons=[
                    f"revision {erratum.revision} is already held; base version "
                    f"{erratum.base_version!r} has not arrived"
                ],
            )
            self._receipts.append(receipt)
            return receipt

        self._documents[key] = erratum
        self._arrival_order.append(key)

        if version_key(erratum.base_version) not in self._version_index:
            sequence = self._next_sequence()
            receipt = Receipt(
                registration_number=erratum.registration_number,
                revision=erratum.revision,
                base_version=erratum.base_version,
                status=DeliveryStatus.PENDING_BASE,
                sequence=sequence,
                reasons=[
                    f"base version {erratum.base_version!r} is not available; "
                    "document held for verification"
                ],
            )
            self._pending.append(erratum)
            self._pending_keys.add(key)
            self._holds.append(
                HoldRecord(
                    registration_number=erratum.registration_number,
                    revision=erratum.revision,
                    base_version=erratum.base_version,
                    sequence=sequence,
                )
            )
            self._receipts.append(receipt)
            return receipt

        return self._process(erratum, version_id=version_id)

    # Backwards/ergonomic aliases for the delivery entry point.
    deliver = receive
    submit = receive
    ingest = receive
    add_erratum = receive

    def _latest_provenance(self, device_id: str, tag: str) -> ProvenanceEntry | None:
        for entry in reversed(self._provenance):
            if entry.device_id == device_id and entry.tag == tag:
                return entry
        return None

    def _stale_reason(
        self,
        device: DeviceItem,
        base_device: DeviceItem | None,
        tag: str,
        proposed: Any,
    ) -> str | None:
        current = device.attributes.get(tag, _MISSING)
        base_value = (
            base_device.attributes.get(tag, _MISSING) if base_device else _MISSING
        )
        if (
            base_value is not _MISSING
            and current is not _MISSING
            and not values_equal(current, base_value)
            and values_equal(proposed, base_value)
        ):
            return "reasserts_value_from_target_base"
        for entry in reversed(self._provenance):
            if entry.device_id != device.device_id or entry.tag != tag:
                continue
            if entry.action == "set" and values_equal(entry.value, proposed):
                latest = self._latest_provenance(device.device_id, tag)
                if latest is not None and not values_equal(latest.value, proposed):
                    return "reasserts_superseded_value"
        return None

    def _process(self, erratum: Erratum, *, version_id: Any = None) -> Receipt:
        sequence = self._next_sequence()
        base_record = self._version_index[version_key(erratum.base_version)]
        base_state = base_record.state

        item_receipts: list[ItemReceipt] = []
        document_issues: list[Issue] = []
        stale_sources: set[str] = set()
        stale_reasons: list[str] = []
        unknown_devices: list[str] = []
        plans: list[tuple[DeviceItem, list[TagChange]]] = []
        effective_changes: list[TagChange] = []

        for correction in erratum.items:
            device = self._state.devices.get(correction.device_id)
            item_receipt = ItemReceipt(
                device_id=correction.device_id, found=device is not None
            )
            if device is None:
                issue = Issue(
                    code="unknown_device",
                    message=(
                        f"device number {correction.device_id!r} does not exist "
                        "in the archive; no attributes were updated"
                    ),
                    device_id=correction.device_id,
                )
                item_receipt.issues.append(issue)
                document_issues.append(issue)
                unknown_devices.append(correction.device_id)
                item_receipts.append(item_receipt)
                continue

            base_device = base_state.devices.get(correction.device_id)
            _planned_merged, changes, plain_skipped = merge_item_attributes(
                device.attributes, correction
            )

            accepted: list[TagChange] = []
            for change in changes:
                if change.action == "set":
                    reason = self._stale_reason(
                        device, base_device, change.tag, change.new_value
                    )
                    if reason is not None:
                        governing = self._latest_provenance(
                            device.device_id, change.tag
                        )
                        stale_change = replace(
                            change,
                            source=governing.source if governing else "",
                            effective=False,
                            reason=reason,
                        )
                        item_receipt.skipped.append(stale_change)
                        stale_reasons.append(
                            f"{device.device_id}.{change.tag}: {reason}"
                        )
                        if governing is not None and governing.source:
                            stale_sources.add(governing.source)
                        continue
                change.source = erratum.registration_number
                accepted.append(change)
                effective_changes.append(change)
                item_receipt.changes.append(change)

            for skipped_change in plain_skipped:
                skipped_change.source = erratum.registration_number
                item_receipt.skipped.append(skipped_change)

            plans.append((device, accepted))
            item_receipts.append(item_receipt)

        key = (erratum.registration_number, str(erratum.revision))

        if self.strict and unknown_devices:
            receipt = Receipt(
                registration_number=erratum.registration_number,
                revision=erratum.revision,
                base_version=erratum.base_version,
                status=DeliveryStatus.REJECTED_UNKNOWN_DEVICE,
                sequence=sequence,
                items=item_receipts,
                issues=document_issues,
                reasons=[f"unknown device number(s): {', '.join(unknown_devices)}"],
            )
            self._receipts.append(receipt)
            self._receipt_by_key[key] = receipt
            raise UnknownDeviceError(
                f"strict mode: unknown device number(s): {unknown_devices}",
                receipt,
            )

        has_stale_skip = any(
            change.reason
            in (
                "reasserts_value_from_target_base",
                "reasserts_superseded_value",
            )
            for item in item_receipts
            for change in item.skipped
        )
        all_unknown = (
            bool(unknown_devices)
            and len(unknown_devices) == len(erratum.items)
            and not effective_changes
        )

        if not effective_changes and all_unknown:
            status = DeliveryStatus.REJECTED_UNKNOWN_DEVICE
            reasons = [f"no existing device number in document: {unknown_devices}"]
            record = RejectionRecord(
                registration_number=erratum.registration_number,
                revision=erratum.revision,
                kind="unknown_device",
                reasons=reasons,
                rejected_by=[],
                detail={"unknown_devices": unknown_devices},
                sequence=sequence,
            )
            self._rejections.append(record)
        elif not effective_changes and has_stale_skip:
            status = DeliveryStatus.REJECTED_STALE
            reasons = [
                "document carries values already confirmed by later corrections"
            ] + stale_reasons
            record = RejectionRecord(
                registration_number=erratum.registration_number,
                revision=erratum.revision,
                kind="stale_value",
                reasons=reasons,
                rejected_by=sorted(stale_sources),
                detail={
                    "stale_tags": [
                        change.to_dict()
                        for item in item_receipts
                        for change in item.skipped
                        if change.effective is False
                        and change.reason not in ("unchanged", "already_absent")
                    ]
                },
                sequence=sequence,
            )
            self._rejections.append(record)
        elif not effective_changes:
            status = DeliveryStatus.NO_OP
            reasons = ["document produced no attribute changes"]
        elif document_issues or has_stale_skip:
            status = DeliveryStatus.APPLIED_WITH_ISSUES
            reasons = []
            if document_issues:
                reasons.append(
                    f"{len(document_issues)} item(s) rejected for "
                    "unknown device numbers"
                )
            if has_stale_skip:
                reasons.append(
                    f"{len(stale_reasons)} stale change(s) skipped; "
                    f"confirmed by {sorted(stale_sources)}"
                )
                self._rejections.append(
                    RejectionRecord(
                        registration_number=erratum.registration_number,
                        revision=erratum.revision,
                        kind="stale_value",
                        reasons=reasons + stale_reasons,
                        rejected_by=sorted(stale_sources),
                        detail={
                            "stale_tags": [
                                change.to_dict()
                                for item in item_receipts
                                for change in item.skipped
                                if change.reason
                                in (
                                    "reasserts_value_from_target_base",
                                    "reasserts_superseded_value",
                                )
                            ]
                        },
                        sequence=sequence,
                    )
                )
            if document_issues:
                self._rejections.append(
                    RejectionRecord(
                        registration_number=erratum.registration_number,
                        revision=erratum.revision,
                        kind="unknown_device",
                        reasons=[issue.message for issue in document_issues],
                        rejected_by=[],
                        detail={"unknown_devices": unknown_devices},
                        sequence=sequence,
                    )
                )
        else:
            status = DeliveryStatus.APPLIED
            reasons = []

        result_version: str | None = None
        if effective_changes:
            for device, accepted in plans:
                device.attributes = apply_changes(device.attributes, accepted)
            result_version = self._next_version_id(version_id)
            for change in effective_changes:
                entry = ProvenanceEntry(
                    device_id=change.device_id,
                    tag=change.tag,
                    action=change.action,
                    value=copy_deep(
                        None if change.action == "clear" else change.new_value
                    ),
                    old_value=copy_deep(change.old_value),
                    source=erratum.registration_number,
                    version_id=result_version,
                    sequence=sequence,
                )
                self._provenance.append(entry)
            self._add_version(
                result_version,
                parent_id=self._versions[-1].id if self._versions else None,
                kind="applied",
                source=erratum.registration_number,
                state=self._state.clone(),
                document_key=key,
            )

        receipt = Receipt(
            registration_number=erratum.registration_number,
            revision=erratum.revision,
            base_version=erratum.base_version,
            status=status,
            sequence=sequence,
            version_id=result_version,
            items=item_receipts,
            issues=document_issues,
            reasons=reasons,
            superseded_by=sorted(stale_sources),
        )
        self._receipts.append(receipt)
        self._receipt_by_key[key] = receipt
        return receipt

    def _next_version_id(self, forced: Any = None) -> str:
        if forced is not None:
            candidate = version_key(forced)
            if candidate not in self._version_index:
                return candidate
        candidate = str(len(self._versions) + 1)
        suffix = 1
        while candidate in self._version_index:
            candidate = f"{len(self._versions) + 1}-{suffix}"
            suffix += 1
        return candidate

    # ---- read models -------------------------------------------------

    def latest_state(self) -> ArchiveState:
        return self._state.clone()

    @property
    def latest(self) -> ArchiveState:
        return self.latest_state()

    def latest_export(self) -> dict[str, Any]:
        """Build the latest export bundle with state and audit links."""

        return {
            "state": self._state.to_dict(),
            "versions": [record.summary() for record in self._versions],
            "receipts": [receipt.to_dict() for receipt in self._receipts],
            "rejections": [record.to_dict() for record in self._rejections],
            "pending": [hold.to_dict() for hold in self._holds],
            "provenance": [entry.to_dict() for entry in self._provenance],
        }

    def export(self) -> dict[str, Any]:
        return self.latest_export()

    def version_state(self, version_id: Any) -> ArchiveState:
        record = self._version_index[version_key(version_id)]
        return record.state.clone()

    def version_summary(self, version_id: Any) -> dict[str, Any]:
        return self._version_index[version_key(version_id)].summary()

    @property
    def versions(self) -> list[VersionRecord]:
        return list(self._versions)

    @property
    def receipts(self) -> list[Receipt]:
        return list(self._receipts)

    @property
    def rejections(self) -> list[RejectionRecord]:
        return list(self._rejections)

    @property
    def holds(self) -> list[HoldRecord]:
        return list(self._holds)

    @property
    def pending_documents(self) -> list[Erratum]:
        return list(self._pending)

    @property
    def provenance_log(self) -> list[ProvenanceEntry]:
        return list(self._provenance)

    def get_device(self, device_id: str) -> DeviceItem:
        return self._state.devices[device_id].clone()

    def get_attribute(self, device_id: str, tag: Any, default: Any = _MISSING) -> Any:
        key = normalize_tag(tag)
        device = self._state.devices.get(device_id)
        if device is None:
            if default is _MISSING:
                raise KeyError(f"unknown device number: {device_id!r}")
            return default
        return device.attributes.get(key, default)

    def provenance_for(
        self, device_id: str | None = None, tag: Any = None
    ) -> list[ProvenanceEntry]:
        tag_key = normalize_tag(tag) if tag is not None else None
        return [
            entry
            for entry in self._provenance
            if (device_id is None or entry.device_id == device_id)
            and (tag_key is None or entry.tag == tag_key)
        ]

    def source_of(self, device_id: str, tag: Any) -> ProvenanceEntry | None:
        key = normalize_tag(tag)
        return self._latest_provenance(device_id, key)

    def find_rejection(
        self, registration_number: str, revision: Any = None
    ) -> RejectionRecord | None:
        for record in reversed(self._rejections):
            if record.registration_number != str(registration_number):
                continue
            if revision is None or str(record.revision) == str(revision):
                return record
        return None

    def receipt_for(
        self, registration_number: str, revision: Any = None
    ) -> Receipt | None:
        for receipt in reversed(self._receipts):
            if receipt.registration_number != str(registration_number):
                continue
            if revision is None or str(receipt.revision) == str(revision):
                if receipt.status != DeliveryStatus.DUPLICATE:
                    return receipt
        for receipt in reversed(self._receipts):
            if receipt.registration_number == str(registration_number):
                return receipt
        return None

    def revisions(self, registration_number: str) -> list[Erratum]:
        return [
            self._documents[key]
            for key in self._arrival_order
            if key[0] == str(registration_number)
        ]

    @staticmethod
    def _revision_order_key(revision: Any) -> tuple[int, float | str]:
        if isinstance(revision, (int, float)) and not isinstance(revision, bool):
            return (0, float(revision))
        for caster in (int, float):
            try:
                return (0, caster(revision))
            except (TypeError, ValueError):
                continue
        return (1, str(revision))

    def document(self, registration_number: str, revision: Any = None) -> Erratum:
        candidates = self.revisions(registration_number)
        if not candidates:
            raise KeyError(
                f"no document with registration number {registration_number!r}"
            )
        if revision is None:
            return max(
                candidates,
                key=lambda document: self._revision_order_key(document.revision),
            )
        for document in candidates:
            if str(document.revision) == str(revision):
                return document
        raise KeyError(
            f"revision {revision!r} of document {registration_number!r} not found"
        )

    def reopen(self, version_id: Any) -> DeviceArchive:
        """Rebuild a published version by replaying the original errata."""

        target_key = version_key(version_id)
        target = self._version_index.get(target_key)
        if target is None:
            raise KeyError(f"unknown published version: {version_id!r}")
        archive = DeviceArchive(
            baseline=self._versions[0].state.clone(),
            initial_version=self.initial_version,
            baseline_number=self.baseline_number,
            device_id_tag=self.device_id_tag,
            sequence_tag=self.sequence_tag,
            strict=self.strict,
        )
        for record in self._versions:
            if record.index > target.index:
                break
            if record.kind == "applied" and record.document_key is not None:
                archive.receive(self._documents[record.document_key])
        return archive

    def to_dataset(self, version_id: Any = None) -> Dataset:
        state = (
            self.version_state(version_id) if version_id is not None else self._state
        )
        return state_to_dataset(
            state,
            sequence_tag=self.sequence_tag,
            device_id_tag=self.device_id_tag,
        )

    def write_dicom(self, path: str, version_id: Any = None) -> str:
        """Write the latest export (or a named version) as a DICOM file."""

        import pydicom
        from pydicom.dataset import FileDataset, FileMetaDataset
        from pydicom.uid import UID, ExplicitVRLittleEndian, generate_uid

        dataset = self.to_dataset(version_id)
        file_meta = FileMetaDataset()
        file_meta.MediaStorageSOPClassUID = UID("1.2.840.10008.5.1.4.1.1.7")
        file_meta.MediaStorageSOPInstanceUID = generate_uid()
        file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        file_dataset = FileDataset(
            path,
            dataset,
            file_meta=file_meta,
            preamble=b"\0" * 128,
            is_implicit_VR=False,
            is_little_endian=True,
        )
        pydicom.dcmwrite(path, file_dataset)
        return path


# Convenience aliases for the main archive class.
Archive = DeviceArchive
CorrectionArchive = DeviceArchive
ErrataArchive = DeviceArchive
DeviceCorrectionArchive = DeviceArchive
CreateArchive = DeviceArchive
create_archive = DeviceArchive
Correction = Erratum
ErrataDocument = Erratum
CorrectionDocument = Erratum
CorrectionNotice = Erratum
Errata = Erratum
DeliveryReceipt = Receipt
DeliveryStatusAlias = DeliveryStatus


def apply_erratum(
    archive: DeviceArchive, document: Erratum | Mapping[str, Any], **kwargs: Any
) -> Receipt:
    """Deliver one erratum to an existing archive."""

    return archive.receive(document, **kwargs)


@overload
def apply_errata(
    baseline: Any,
    errata: Iterable[Erratum | Mapping[str, Any]],
    *,
    return_archive: Literal[False] = False,
    **kwargs: Any,
) -> tuple[ArchiveState, list[Receipt]]: ...


@overload
def apply_errata(
    baseline: Any,
    errata: Iterable[Erratum | Mapping[str, Any]],
    *,
    return_archive: Literal[True],
    **kwargs: Any,
) -> DeviceArchive: ...


def apply_errata(
    baseline: Any,
    errata: Iterable[Erratum | Mapping[str, Any]],
    *,
    return_archive: bool = False,
    **kwargs: Any,
) -> tuple[ArchiveState, list[Receipt]] | DeviceArchive:
    """Create an archive from a baseline and deliver all errata.

    By default returns ``(latest_state, receipts)``; pass
    ``return_archive=True`` to receive the stateful :class:`DeviceArchive`.
    """

    archive = DeviceArchive(baseline=baseline, **kwargs)
    receipts = [archive.receive(document) for document in errata]
    if return_archive:
        return archive
    return archive.latest_state(), receipts


def process_errata(
    baseline: Any, errata: Iterable[Erratum | Mapping[str, Any]], **kwargs: Any
) -> tuple[ArchiveState, list[Receipt]]:
    """Functional wrapper around :func:`apply_errata`."""

    state, receipts = apply_errata(baseline, errata, return_archive=False, **kwargs)
    return state, receipts


def correct_dataset(
    dataset: Dataset,
    errata: Iterable[Erratum | Mapping[str, Any]],
    *,
    sequence_tag: Any = DEFAULT_SEQUENCE_TAG,
    device_id_tag: Any = DEFAULT_DEVICE_ID_TAG,
    **kwargs: Any,
) -> Dataset:
    """Apply errata to a pydicom dataset and return the corrected dataset."""

    state = dataset_to_state(
        dataset, sequence_tag=sequence_tag, device_id_tag=device_id_tag
    )
    archive = DeviceArchive(
        baseline=state,
        device_id_tag=device_id_tag,
        sequence_tag=sequence_tag,
        **kwargs,
    )
    for document in errata:
        archive.receive(document)
    return state_to_dataset(
        archive.latest_state(),
        sequence_tag=sequence_tag,
        device_id_tag=device_id_tag,
    )


# ---------------------------------------------------------------------------
# pydicom bridge
# ---------------------------------------------------------------------------


def _assign_element(owner: Dataset, tag_key: str, value: Any) -> None:
    tag = to_pydicom_tag(tag_key)
    if value is None:
        return
    try:
        vr = dictionary_VR(tag)
    except Exception:
        vr = "UN"
    if vr == "SQ":
        return
    if tag in owner:
        owner[tag].value = value
        return
    try:
        owner[tag] = value
    except Exception:
        owner.add_new(tag, vr if vr != "UN" else "UN", value)


def state_to_dataset(
    state: ArchiveState,
    *,
    sequence_tag: Any = DEFAULT_SEQUENCE_TAG,
    device_id_tag: Any = DEFAULT_DEVICE_ID_TAG,
) -> Dataset:
    """Render an archive state as a pydicom dataset with a device sequence."""

    dataset = Dataset()
    for tag_key, value in state.attributes.items():
        _assign_element(dataset, tag_key, value)

    sequence = Sequence()
    device_tag_key = normalize_tag(device_id_tag)
    for device_id in state.order:
        item_state = state.devices[device_id]
        item = Dataset()
        for tag_key, value in item_state.attributes.items():
            _assign_element(item, tag_key, value)
        if device_tag_key not in item:
            _assign_element(item, device_tag_key, device_id)
        sequence.append(item)

    sequence_key = normalize_tag(sequence_tag)
    sequence_tag_obj = to_pydicom_tag(sequence_key)
    dataset.add_new(sequence_tag_obj, "SQ", sequence)
    return dataset


def dataset_to_state(
    dataset: Dataset,
    *,
    sequence_tag: Any = DEFAULT_SEQUENCE_TAG,
    device_id_tag: Any = DEFAULT_DEVICE_ID_TAG,
) -> ArchiveState:
    """Read a device sequence from a pydicom dataset into an archive state."""

    sequence_key = normalize_tag(sequence_tag)
    device_key = normalize_tag(device_id_tag)
    sequence_tag_obj = to_pydicom_tag(sequence_key)
    if sequence_tag_obj not in dataset:
        raise ArchiveError(
            f"dataset has no device sequence {tag_label(sequence_tag_obj)}"
        )
    sequence = dataset[sequence_tag_obj].value
    if not isinstance(sequence, Sequence):
        sequence = Sequence(sequence)

    state = ArchiveState()
    fallback_tags = (
        device_key,
        normalize_tag("DeviceSerialNumber"),
        normalize_tag("DeviceUID"),
    )
    for index, item in enumerate(sequence, start=1):
        device_id: Any = None
        for candidate in fallback_tags:
            candidate_tag = to_pydicom_tag(candidate)
            if candidate_tag in item:
                raw = item[candidate_tag].value
                if isinstance(raw, MultiValue):
                    raw = list(raw)[0] if raw else None
                if raw is not None and str(raw) != "":
                    device_id = str(raw)
                    break
        if device_id is None:
            device_id = f"SEQUENCE-ITEM-{index}"

        attributes: dict[str, Any] = {}
        for element in item:
            if element.VR == "SQ":
                continue
            value = element.value
            if isinstance(value, MultiValue):
                value = list(value)
            elif isinstance(value, bytes):
                value = value.decode("utf-8", errors="replace")
            attributes[normalize_tag(element.tag)] = value
        state.devices[device_id] = DeviceItem(
            device_id=device_id, attributes=attributes
        )
        state.order.append(device_id)

    for element in dataset:
        if element.tag == sequence_tag_obj or element.VR == "SQ":
            continue
        value = element.value
        if isinstance(value, MultiValue):
            value = list(value)
        elif isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        state.attributes[normalize_tag(element.tag)] = value
    return state


# ---------------------------------------------------------------------------
# Executable demonstration and JSON job CLI
# ---------------------------------------------------------------------------


def build_demo() -> tuple[DeviceArchive, dict[str, Any]]:
    """Construct the story from the task statement as a runnable scenario."""

    manufacturer = normalize_tag("Manufacturer")
    station_name = normalize_tag("StationName")
    gantry_id = normalize_tag("GantryID")
    software_versions = normalize_tag("SoftwareVersions")
    serial_number = normalize_tag("DeviceSerialNumber")
    device_id_tag = normalize_tag("DeviceID")

    baseline = {
        "initial_version": "1",
        "devices": [
            {
                "device_id": "DEV-A-001",
                "attributes": {
                    device_id_tag: "DEV-A-001",
                    manufacturer: "ACME Imaging",
                    gantry_id: "GANTRY-A-1",
                    station_name: "STATION-A-01",
                    serial_number: "SN-A-0001",
                },
            },
            {
                "device_id": "DEV-B-002",
                "attributes": {
                    device_id_tag: "DEV-B-002",
                    manufacturer: "ACME Imaging",
                    gantry_id: "GANTRY-B-2",
                    station_name: "STATION-B-02",
                    software_versions: "SW-1.0",
                    serial_number: "SN-B-0002",
                },
            },
        ],
    }

    first_erratum = {
        "registration_number": "REG-ERR-2026-001",
        "revision": 1,
        "base_version": "1",
        "items": [
            {
                "device_id": "DEV-B-002",
                "values": {
                    manufacturer: "ACME Imaging GmbH",
                    software_versions: "SW-2.1",
                },
                "clear_tags": [station_name],
            }
        ],
    }

    late_old_erratum = {
        "registration_number": "REG-ERR-2025-009",
        "revision": 1,
        "base_version": "1",
        "items": [
            {
                "device_id": "DEV-B-002",
                "values": {
                    manufacturer: "ACME Imaging",
                    software_versions: "SW-1.0",
                    station_name: "STATION-B-02",
                },
            }
        ],
    }

    later_supplement = {
        "registration_number": "REG-ERR-2026-002",
        "revision": 1,
        "base_version": "2",
        "items": [
            {
                "device_id": "DEV-B-002",
                "values": {serial_number: "SN-B-0002-R2"},
            }
        ],
    }

    archive = DeviceArchive(baseline={"devices": baseline["devices"]})
    first_receipt = archive.receive(first_erratum)
    stale_receipt = archive.receive(late_old_erratum)
    supplement_receipt = archive.receive(later_supplement)

    story = {
        "baseline": baseline,
        "first_erratum": first_erratum,
        "late_old_erratum": late_old_erratum,
        "later_supplement": later_supplement,
        "receipts": [first_receipt, stale_receipt, supplement_receipt],
    }
    return archive, story


def demo() -> int:
    archive, story = build_demo()
    state = archive.latest_state()
    print("Device archive errata workflow demo")
    print("=" * 60)
    for device_id in state.order:
        device = state.devices[device_id]
        print(f"Sequence item {device_id}:")
        for tag, value in device.attributes.items():
            source = archive.source_of(device_id, tag)
            origin = source.source if source else "?"
            print(f"  {tag_label(tag):32s} = {value!r:<24} via {origin}")
        cleared = [
            change.tag
            for receipt in archive.receipts
            for change in receipt.cleared_tags
        ]
        if cleared:
            print(f"  explicitly cleared: {[tag_label(tag) for tag in cleared]}")
    print("-" * 60)
    for rejection in archive.rejections:
        print(
            f"Rejected {rejection.kind} document {rejection.registration_number} "
            f"revision {rejection.revision}; trace back to confirming "
            f"document(s): {rejection.rejected_by}"
        )
        for reason in rejection.reasons:
            print(f"  - {reason}")
    print("-" * 60)
    reopened = archive.reopen("1")
    print(
        "Reopened published version 1 from original report: "
        f"{len(reopened.latest_state().order)} sequence item(s)"
    )
    reopened_v2 = archive.reopen("2")
    station_key = normalize_tag("StationName")
    station_present = station_key in reopened_v2.get_device("DEV-B-002").attributes
    print(
        "Reopened published version 2 from original erratum "
        f"REG-ERR-2026-001: StationName present = {station_present}"
    )
    return 0


def _load_job(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        data: dict[str, Any] = json.load(handle)
    return data


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m pydicom.device_archive",
        description="Process DICOM device archive errata documents.",
    )
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("demo", help="run the built-in end-to-end story")

    run_parser = subparsers.add_parser("run", help="process a JSON job file")
    run_parser.add_argument("job", help="path to the JSON job file")
    run_parser.add_argument("-o", "--output", help="path for the latest export JSON")
    run_parser.add_argument("--checkpoint", help="path for the checkpoint JSON")

    args = parser.parse_args(argv)
    if args.command == "demo":
        return demo()
    if args.command == "run":
        job = _load_job(args.job)
        archive = DeviceArchive(
            baseline=job.get("baseline"),
            initial_version=job.get("initial_version", DEFAULT_INITIAL_VERSION),
            device_id_tag=job.get("device_id_tag", DEFAULT_DEVICE_ID_TAG),
            sequence_tag=job.get("sequence_tag", DEFAULT_SEQUENCE_TAG),
            strict=bool(job.get("strict", False)),
        )
        for document in job.get("errata", []):
            archive.receive(document)
        export = archive.latest_export()
        output = json.dumps(export, ensure_ascii=False, indent=2, default=_json_default)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as handle:
                handle.write(output + "\n")
        else:
            print(output)
        if args.checkpoint:
            archive.save_json(args.checkpoint)
        print(
            f"processed {len(archive.receipts)} delivery receipt(s); "
            f"{len(archive.rejections)} rejection record(s); "
            f"{len(archive.pending_documents)} pending document(s)",
            file=__import__("sys").stderr,
        )
        return 0
    parser.print_help()
    return 0


__all__ = [
    "ArchiveError",
    "InvalidErratum",
    "UnknownDeviceError",
    "DeliveryStatus",
    "Status",
    "DeviceItem",
    "ArchiveState",
    "ItemCorrection",
    "Erratum",
    "Issue",
    "TagChange",
    "ItemReceipt",
    "Receipt",
    "RejectionRecord",
    "HoldRecord",
    "ProvenanceEntry",
    "VersionRecord",
    "DeviceArchive",
    "Archive",
    "CorrectionArchive",
    "ErrataArchive",
    "DeviceCorrectionArchive",
    "CreateArchive",
    "create_archive",
    "Correction",
    "Errata",
    "ErrataDocument",
    "CorrectionDocument",
    "CorrectionNotice",
    "DeliveryReceipt",
    "normalize_tag",
    "tag_pair",
    "tag_label",
    "to_pydicom_tag",
    "values_equal",
    "version_key",
    "merge_item_attributes",
    "apply_changes",
    "apply_erratum",
    "apply_errata",
    "process_errata",
    "state_to_dataset",
    "dataset_to_state",
    "correct_dataset",
    "build_demo",
    "demo",
    "main",
    "DEFAULT_SEQUENCE_TAG",
    "DEFAULT_DEVICE_ID_TAG",
    "DEFAULT_INITIAL_VERSION",
    "DEFAULT_BASELINE_NUMBER",
]


if __name__ == "__main__":
    raise SystemExit(main())
