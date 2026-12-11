"""Runnable sample: dual-format package reports with rotating calibration rules.

The warehouse desk exchanges reports holding generic :class:`Package` objects.
Two outlets consume the same logical reports in two wire formats:

* the array outlet sees every package as a sequence ``[items, external_id]``,
  where the package items occupy the first slot and the optional external id
  the second;
* the field-mapping outlet sees every package as a mapping, where the package
  items travel under ``entries`` and the optional external id under
  ``external_id``.

Two calibration rules rotate how ``Package[Item[T]]`` entries are decoded. A
report binds the rule version active when it is opened, so rotating the rules
never changes a report already being read. Each outlet owns its hook cache;
preparation work is therefore done once per concrete received type and can be
inspected through :class:`HookPreparation` and :class:`CalibrationPreparation`.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from enum import Enum
from typing import Any, Generic, Optional, TypeVar, get_args, get_origin

from attrs import define

from cattrs import BaseConverter
from cattrs.errors import AttributeValidationNote, IterableValidationNote
from cattrs.gen import make_dict_structure_fn

__all__ = [
    "RULE_V1",
    "RULE_V2",
    "ArrayReportReader",
    "CalibrationPreparation",
    "CalibrationRule",
    "HookPreparation",
    "Item",
    "MappingReportReader",
    "OpenReport",
    "Package",
    "PackageReceipt",
    "ReportReadError",
    "ReportReceipt",
    "SubmissionStatus",
    "WarehouseDesk",
    "dump_array_report",
    "dump_mapping_report",
]

T = TypeVar("T")


@define
class Item(Generic[T]):
    """A calibrated entry. ``tag`` is optional and defaults to no tag."""

    amount: T
    tag: Optional[str] = None


@define
class Package(Generic[T]):
    """A package. The package always exists; ``items`` itself may be null."""

    items: Optional[list[T]] = None
    external_id: Optional[str] = None


class SubmissionStatus(Enum):
    """How an external id arrived on the wire."""

    NOT_SUBMITTED = "not_submitted"
    EXPLICIT_NULL = "explicit_null"
    PRESENT = "present"


@define
class PackageReceipt:
    external_id_status: SubmissionStatus


@define
class ReportReceipt:
    packages: list[PackageReceipt]


class ReportReadError(Exception):
    """A single package could not be read.

    :param location: The package and field path that failed.
    :param reason: The underlying validation message.
    """

    def __init__(self, location: str, reason: str) -> None:
        super().__init__(f"{location}: {reason}")
        self.location = location
        self.reason = reason


@define
class HookPreparation:
    """A structure hook was generated for ``target`` on one outlet."""

    target: Any


@define
class CalibrationPreparation:
    """A report type was bound to a calibration rule version on the desk."""

    target: Any
    rule_version: int


def _is_package(type_: Any) -> bool:
    return get_origin(type_) is Package


def _is_item(type_: Any) -> bool:
    return get_origin(type_) is Item


def _package_type_name(type_: Any) -> str:
    origin = get_origin(type_)
    if origin is None:
        return type_.__name__
    args = ", ".join(_package_type_name(arg) for arg in get_args(type_))
    return f"{origin.__name__}[{args}]"


def _collect_notes(exc: BaseException) -> list[tuple[str, Any]]:
    """Collect validation notes depth-first as ``(kind, value)`` pairs."""
    found: list[tuple[str, Any]] = []
    pending = [exc]
    while pending:
        current = pending.pop()
        for note in getattr(current, "__notes__", ()):
            if isinstance(note, AttributeValidationNote):
                found.append(("attr", note.name))
            elif isinstance(note, IterableValidationNote):
                found.append(("index", note.index))
        pending.extend(getattr(current, "exceptions", ()))
    return found


def _leaf_reason(exc: BaseException) -> str:
    current = exc
    seen: set[int] = set()
    while id(current) not in seen:
        seen.add(id(current))
        sub = getattr(current, "exceptions", None)
        if not sub:
            break
        current = sub[0]
    return str(current)


@define
class CalibrationRule:
    """A calibration version and its entry decoder.

    ``decode_entries`` turns raw entry payloads into dictionaries understood by
    the generated :class:`Item` structure hook. Version 1 already uses those
    dictionaries; version 2 uses scalar or pair arrays and normalizes them.
    """

    version: int
    decode_entries: Callable[[list[Any]], list[Mapping[str, Any]]]


def _decode_v1_entries(raw: list[Any]) -> list[Mapping[str, Any]]:
    return raw


def _decode_v2_entries(raw: list[Any]) -> list[Mapping[str, Any]]:
    decoded: list[Mapping[str, Any]] = []
    for entry in raw:
        if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
            amount, tag = entry
            decoded.append({"amount": amount, "tag": tag})
        else:
            decoded.append({"amount": entry})
    return decoded


RULE_V1 = CalibrationRule(1, _decode_v1_entries)
RULE_V2 = CalibrationRule(2, _decode_v2_entries)

_rule_version: ContextVar[int] = ContextVar("rule_version", default=RULE_V1.version)


class _BaseReportReader:
    """Shared machinery for the two outlet formats."""

    format_name: str = ""

    def __init__(self) -> None:
        self._converter = BaseConverter()
        self.hook_preparations: list[HookPreparation] = []
        self._converter.register_structure_hook_factory(_is_item, self._make_item_hook)
        self._converter.register_structure_hook_factory(
            _is_package, self._make_package_hook
        )

    def _make_item_hook(self, type_: Any) -> Callable[[Any, Any], Item]:
        self.hook_preparations.append(HookPreparation(type_))
        return make_dict_structure_fn(type_, self._converter)

    def _make_package_hook(self, type_: Any) -> Callable[[Any, Any], Package]:
        self.hook_preparations.append(HookPreparation(type_))
        item_type = get_args(type_)[0]
        entries_type = Optional[list[item_type]]

        def structure_package(wire: Any, _: Any) -> Package:
            raw_entries, external_id = self._split_wire(wire, type_, item_type)
            entries = self._structure_entries(
                raw_entries, item_type, entries_type, type_
            )
            return Package(entries, external_id)

        return structure_package

    def _structure_entries(
        self, raw_entries: Any, item_type: Any, entries_type: Any, package_type: Any
    ) -> Optional[list[Any]]:
        if raw_entries is None:
            return None
        rule_version = _rule_version.get()
        try:
            if _is_item(item_type) and rule_version == RULE_V2.version:
                prepared = RULE_V2.decode_entries(raw_entries)
                return self._converter.structure(prepared, entries_type)
            return self._converter.structure(raw_entries, entries_type)
        except Exception as exc:
            location = self._format_error_location(package_type, exc)
            raise ReportReadError(location, _leaf_reason(exc)) from exc

    def _split_wire(
        self, wire: Any, package_type: Any, item_type: Any
    ) -> tuple[Any, Any]:
        raise NotImplementedError

    def _external_id_status(self, package_wire: Any) -> SubmissionStatus:
        raise NotImplementedError

    def _items_location(self) -> str:
        raise NotImplementedError

    def _format_error_location(self, package_type: Any, exc: BaseException) -> str:
        segments = [_package_type_name(package_type), self._items_location()]
        for kind, value in _collect_notes(exc):
            if kind == "index":
                segments.append(f"[{value}]")
            else:
                segments.append(f".{value}")
        return "".join(segments)

    def read_report(self, wire: Sequence[Any], report_type: Any) -> tuple[Any, ...]:
        type_args = get_args(report_type)
        if type_args and type_args[-1] is Ellipsis:
            package_types = [type_args[0]] * len(wire)
        else:
            package_types = list(type_args)
            if len(wire) != len(package_types):
                problem = "Not enough" if len(wire) < len(package_types) else "Too many"
                raise ReportReadError(
                    str(report_type), f"{problem} packages in report for {report_type}"
                )
        packages = []
        for package_wire, package_type in zip(wire, package_types):
            packages.append(self.structure_package(package_wire, package_type))
        return tuple(packages)

    def structure_package(self, wire: Any, package_type: Any) -> Package:
        hook = self._converter.get_structure_hook(package_type)
        return hook(wire, package_type)

    def receipt(self, wire: Sequence[Any], report_type: Any) -> ReportReceipt:
        statuses = [
            PackageReceipt(self._external_id_status(package_wire))
            for package_wire in wire
        ]
        return ReportReceipt(statuses)

    def _external_id_status(self, package_wire: Any) -> SubmissionStatus:
        raise NotImplementedError


class ArrayReportReader(_BaseReportReader):
    """Reads packages as ``[items, external_id]`` sequences."""

    format_name = "array"

    def _split_wire(
        self, wire: Any, package_type: Any, item_type: Any
    ) -> tuple[Any, Any]:
        if not isinstance(wire, Sequence) or isinstance(wire, (str, bytes)):
            raise ReportReadError(
                _package_type_name(package_type),
                f"expected an array package, got {type(wire).__name__}",
            )
        raw_entries = wire[0]
        external_id = wire[1] if len(wire) > 1 else None
        return raw_entries, external_id

    def _external_id_status(self, package_wire) -> SubmissionStatus:
        if len(package_wire) < 2:
            return SubmissionStatus.NOT_SUBMITTED
        if package_wire[1] is None:
            return SubmissionStatus.EXPLICIT_NULL
        return SubmissionStatus.PRESENT

    def _items_location(self) -> str:
        return "[0]"


class MappingReportReader(_BaseReportReader):
    """Reads packages as ``{"entries": ..., "external_id": ...}`` mappings."""

    format_name = "mapping"

    def _split_wire(
        self, wire: Any, package_type: Any, item_type: Any
    ) -> tuple[Any, Any]:
        if not isinstance(wire, Mapping):
            raise ReportReadError(
                _package_type_name(package_type),
                f"expected a mapping package, got {type(wire).__name__}",
            )
        if "entries" not in wire:
            raise ReportReadError(
                _package_type_name(package_type), "missing required field 'entries'"
            )
        return wire["entries"], wire.get("external_id")

    def _external_id_status(self, package_wire) -> SubmissionStatus:
        if "external_id" not in package_wire:
            return SubmissionStatus.NOT_SUBMITTED
        if package_wire["external_id"] is None:
            return SubmissionStatus.EXPLICIT_NULL
        return SubmissionStatus.PRESENT

    def _items_location(self) -> str:
        return ".entries"


@define
class OpenReport:
    """A report bound to the calibration version active when it was opened."""

    reader: _BaseReportReader
    wire: Sequence[Any]
    report_type: Any
    rule_version: int

    def read_all(self) -> tuple[Any, ...]:
        token = _rule_version.set(self.rule_version)
        try:
            return self.reader.read_report(self.wire, self.report_type)
        finally:
            _rule_version.reset(token)

    def read_package(self, index: int) -> Any:
        token = _rule_version.set(self.rule_version)
        try:
            type_args = get_args(self.report_type)
            if type_args and type_args[-1] is Ellipsis:
                target = type_args[0]
            else:
                target = type_args[index]
            return self.reader.structure_package(self.wire[index], target)
        finally:
            _rule_version.reset(token)

    def receipt(self) -> ReportReceipt:
        return self.reader.receipt(self.wire, self.report_type)


@define
class _ReportRecord:
    wire: Sequence[Any]
    wire_format: str
    report_type: Any
    rule_version: int


def _dump_item(item: Any, rule: CalibrationRule) -> Any:
    if not isinstance(item, Item):
        # Plain scalar packages (for example Package[int]) pass through.
        return item
    if rule.version == RULE_V2.version:
        if item.tag is None:
            return item.amount
        return [item.amount, item.tag]
    payload: dict[str, Any] = {"amount": item.amount}
    if item.tag is not None:
        payload["tag"] = item.tag
    return payload


def _dump_entries(items: Optional[list[Any]], rule: CalibrationRule) -> Any:
    if items is None:
        return None
    return [_dump_item(item, rule) for item in items]


def dump_array_report(
    packages: Sequence[Package],
    rule: CalibrationRule = RULE_V1,
    explicit_nulls: frozenset[int] = frozenset(),
) -> list[Any]:
    """Serialize packages to array wire; null external ids are omitted."""
    wire = []
    for index, package in enumerate(packages):
        entries = _dump_entries(package.items, rule)
        if package.external_id is None and index not in explicit_nulls:
            wire.append([entries])
        else:
            wire.append([entries, package.external_id])
    return wire


def dump_mapping_report(
    packages: Sequence[Package],
    rule: CalibrationRule = RULE_V1,
    explicit_nulls: frozenset[int] = frozenset(),
) -> list[dict[str, Any]]:
    """Serialize packages to mapping wire; null external ids are omitted."""
    wire = []
    for index, package in enumerate(packages):
        payload = {"entries": _dump_entries(package.items, rule)}
        if package.external_id is not None or index in explicit_nulls:
            payload["external_id"] = package.external_id
        wire.append(payload)
    return wire


class WarehouseDesk:
    """Holds the two outlets, emits reports and rotates calibration rules."""

    def __init__(self) -> None:
        self.array_outlet = ArrayReportReader()
        self.mapping_outlet = MappingReportReader()
        self._rule: CalibrationRule = RULE_V1
        self._reports: dict[int, _ReportRecord] = {}
        self._next_report_id = 0
        self.calibration_preparations: list[CalibrationPreparation] = []
        self._calibrated: set[tuple[Any, int]] = set()

    @property
    def rule(self) -> CalibrationRule:
        return self._rule

    def rotate_rules(self) -> CalibrationRule:
        self._rule = RULE_V2 if self._rule is RULE_V1 else RULE_V1
        return self._rule

    def emit(
        self,
        packages: Sequence[Package],
        report_type: Any,
        wire_format: str,
        explicit_nulls: frozenset[int] = frozenset(),
    ) -> int:
        if wire_format == "array":
            wire = dump_array_report(packages, self._rule, explicit_nulls)
        elif wire_format == "mapping":
            wire = dump_mapping_report(packages, self._rule, explicit_nulls)
        else:
            raise ValueError(f"unknown report format {wire_format!r}")
        report_id = self._next_report_id
        self._next_report_id += 1
        self._reports[report_id] = _ReportRecord(
            wire, wire_format, report_type, self._rule.version
        )
        return report_id

    def _bind_calibration(self, report_type: Any, rule_version: int) -> None:
        type_args = get_args(report_type)
        if type_args and type_args[-1] is Ellipsis:
            targets = [type_args[0]]
        else:
            targets = list(type_args)
        for target in targets:
            key = (target, rule_version)
            if key not in self._calibrated:
                self._calibrated.add(key)
                self.calibration_preparations.append(
                    CalibrationPreparation(target, rule_version)
                )

    def open(self, report_id: int) -> OpenReport:
        record = self._reports[report_id]
        reader = (
            self.array_outlet if record.wire_format == "array" else self.mapping_outlet
        )
        self._bind_calibration(record.report_type, record.rule_version)
        return OpenReport(reader, record.wire, record.report_type, record.rule_version)

    def report_wire(self, report_id: int) -> Sequence[Any]:
        """Return the stored raw wire of a previously emitted report."""
        return self._reports[report_id].wire

    def read(
        self,
        wire: Sequence[Any],
        report_type: Any,
        wire_format: str,
        rule_version: Optional[int] = None,
    ) -> tuple[Any, ...]:
        """Read a foreign wire directly, binding current or given rule version."""
        version = self._rule.version if rule_version is None else rule_version
        reader = self.array_outlet if wire_format == "array" else self.mapping_outlet
        self._bind_calibration(report_type, version)
        token = _rule_version.set(version)
        try:
            return reader.read_report(wire, report_type)
        finally:
            _rule_version.reset(token)

    def hook_preparations(self) -> list[HookPreparation]:
        return (
            self.array_outlet.hook_preparations + self.mapping_outlet.hook_preparations
        )


def _demo() -> None:
    desk = WarehouseDesk()
    shared = (Package([1, 0], None), Package(["0", ""], "ext-2"))
    report_type = tuple[Package[int], Package[str]]

    array_id = desk.emit(shared, report_type, "array")
    mapping_id = desk.emit(
        shared, report_type, "mapping", explicit_nulls=frozenset({0})
    )
    sys.stdout.write("array wire:    " + json.dumps(desk.report_wire(array_id)) + "\n")
    sys.stdout.write(
        "mapping wire:  " + json.dumps(desk.report_wire(mapping_id)) + "\n"
    )
    sys.stdout.write("array read:    " + repr(desk.open(array_id).read_all()) + "\n")
    sys.stdout.write("mapping read:  " + repr(desk.open(mapping_id).read_all()) + "\n")

    calibrated = [Package([Item(0), Item(0, "")])]
    calibrated_type = tuple[Package[Item[int]], ...]
    desk.rotate_rules()
    calibrated_id = desk.emit(calibrated, calibrated_type, "mapping")
    sys.stdout.write(
        "v2 wire:       " + json.dumps(desk.report_wire(calibrated_id)) + "\n"
    )
    sys.stdout.write(
        "v2 read:       " + repr(desk.open(calibrated_id).read_all()) + "\n"
    )


if __name__ == "__main__":
    _demo()
