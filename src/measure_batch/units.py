"""Units, conversion rules and the versioned conversion registry.

The registry is append-only at the version level.  A registry *change* is a
staged set of rules that can be committed (becoming the current version) or
aborted (leaving the current version untouched, or rolling a committed change
back to its parent version).  Every conversion actually applied to a record is
captured as an immutable :class:`ConversionBinding`, so later registry changes
(including an abort) can never rewrite the conversion already used.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from .errors import RegistryChangeError, UnknownUnitError

CELSIUS = "摄氏"
HALF_CELSIUS = "半度"

_UNIT_ALIASES: dict[str, str] = {
    "摄氏": CELSIUS,
    "摄氏度": CELSIUS,
    "摄氏温度": CELSIUS,
    "℃": CELSIUS,
    "°c": CELSIUS,
    "oc": CELSIUS,
    "celsius": CELSIUS,
    "c": CELSIUS,
    "temperature_c": CELSIUS,
    "half": HALF_CELSIUS,
    "半度": HALF_CELSIUS,
    "半摄氏度": HALF_CELSIUS,
    "半摄氏": HALF_CELSIUS,
    "半℃": HALF_CELSIUS,
    "half-degree": HALF_CELSIUS,
    "half_degree": HALF_CELSIUS,
    "halfdegree": HALF_CELSIUS,
    "half-celsius": HALF_CELSIUS,
    "half_celsius": HALF_CELSIUS,
    "halfcelsius": HALF_CELSIUS,
}


def normalize_unit(unit: Optional[str]) -> str:
    """Return the canonical code for a unit label.

    Known aliases (Chinese labels and common English codes) fold together.
    Unknown labels are preserved verbatim (trimmed) so that an unknown incoming
    unit remains visible instead of being guessed away.
    """

    if unit is None:
        return ""
    text = str(unit).strip()
    if not text:
        return ""
    key = text.lower().replace(" ", "").replace("_", "")
    return _UNIT_ALIASES.get(key, _UNIT_ALIASES.get(text.lower(), text))


def normalize_number(value: Any) -> int | float:
    """Coerce a parsed quantity, turning integral floats into ints."""

    if isinstance(value, bool):
        raise ValueError("boolean is not a measurement quantity")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    text = str(value).strip()
    try:
        as_int = int(text)
    except ValueError:
        as_float = float(text)
        return int(as_float) if as_float.is_integer() else as_float
    return as_int


def convert_quantity(value: Any, factor: float) -> int | float:
    """Apply a ``raw * factor`` conversion and normalise integral results."""

    quantity = normalize_number(value)
    result = quantity * factor
    if isinstance(result, float) and result.is_integer():
        return int(result)
    return result


def canonical_json(payload: Mapping[str, Any]) -> str:
    """Deterministic JSON encoding used for fingerprints and signatures."""

    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    )


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if isinstance(obj, (set, tuple)):
        return list(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


@dataclass(frozen=True)
class ConversionRule:
    """A single unit conversion rule belonging to a registry version."""

    rule_id: str
    from_unit: str
    to_unit: str = CELSIUS
    factor: float = 1.0
    definition_id: Optional[str] = None
    definition_version: Optional[str] = None
    signature: Optional[str] = None
    note: str = ""

    def applies_to(self, unit: Optional[str]) -> bool:
        return normalize_unit(self.from_unit) == normalize_unit(unit)

    def apply(self, value: Any) -> int | float:
        return convert_quantity(value, self.factor)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "from_unit": self.from_unit,
            "to_unit": self.to_unit,
            "factor": self.factor,
            "definition_id": self.definition_id,
            "definition_version": self.definition_version,
            "signature": self.signature,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConversionRule:
        return cls(
            rule_id=data["rule_id"],
            from_unit=data["from_unit"],
            to_unit=data.get("to_unit", CELSIUS),
            factor=float(data.get("factor", 1.0)),
            definition_id=data.get("definition_id"),
            definition_version=data.get("definition_version"),
            signature=data.get("signature"),
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class ConversionBinding:
    """Immutable record of the exact conversion used for one entry/output."""

    rule_id: str
    registry_version: str
    from_unit: str
    to_unit: str
    factor: float
    definition_id: Optional[str] = None
    definition_version: Optional[str] = None
    signature: Optional[str] = None

    @property
    def description(self) -> str:
        return f"{self.from_unit} x {self.factor:g} -> {self.to_unit}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "registry_version": self.registry_version,
            "from_unit": self.from_unit,
            "to_unit": self.to_unit,
            "factor": self.factor,
            "definition_id": self.definition_id,
            "definition_version": self.definition_version,
            "signature": self.signature,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConversionBinding:
        return cls(
            rule_id=data["rule_id"],
            registry_version=data["registry_version"],
            from_unit=data["from_unit"],
            to_unit=data["to_unit"],
            factor=float(data["factor"]),
            definition_id=data.get("definition_id"),
            definition_version=data.get("definition_version"),
            signature=data.get("signature"),
        )


@dataclass(frozen=True)
class RegistryVersion:
    """An immutable snapshot of the complete active rule set."""

    version_id: str
    sequence: int
    rules: tuple[ConversionRule, ...]
    created_at: str
    change_id: Optional[str] = None

    def rule_for(self, unit: Optional[str]) -> Optional[ConversionRule]:
        target = normalize_unit(unit)
        for rule in self.rules:
            if normalize_unit(rule.from_unit) == target:
                return rule
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "sequence": self.sequence,
            "created_at": self.created_at,
            "change_id": self.change_id,
            "rules": [rule.to_dict() for rule in self.rules],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegistryVersion:
        return cls(
            version_id=data["version_id"],
            sequence=int(data["sequence"]),
            rules=tuple(
                ConversionRule.from_dict(rule) for rule in data.get("rules", [])
            ),
            created_at=data.get("created_at", ""),
            change_id=data.get("change_id"),
        )


class RegistryChange:
    """A staged registry change with explicit commit/abort lifecycle."""

    PROPOSED = "proposed"
    COMMITTED = "committed"
    ABORTED = "aborted"

    def __init__(
        self,
        registry: ConversionRegistry,
        change_id: str,
        rules: list[ConversionRule],
        parent_version_id: str,
        created_at: str,
        kind: str = "upsert_rules",
    ) -> None:
        self._registry = registry
        self.change_id = change_id
        self.rules = tuple(rules)
        self.parent_version_id = parent_version_id
        self.kind = kind
        self.created_at = created_at
        self.status = self.PROPOSED
        self.result_version_id: Optional[str] = None
        self.committed_at: Optional[str] = None
        self.aborted_at: Optional[str] = None
        self.abort_reason: Optional[str] = None

    @property
    def is_proposed(self) -> bool:
        return self.status == self.PROPOSED

    @property
    def is_committed(self) -> bool:
        return self.status == self.COMMITTED

    @property
    def is_aborted(self) -> bool:
        return self.status == self.ABORTED

    def commit(self) -> RegistryVersion:
        return self._registry._commit_change(self)

    def abort(self, reason: Optional[str] = None) -> RegistryChange:
        self._registry._abort_change(self, reason=reason)
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "kind": self.kind,
            "status": self.status,
            "parent_version_id": self.parent_version_id,
            "result_version_id": self.result_version_id,
            "created_at": self.created_at,
            "committed_at": self.committed_at,
            "aborted_at": self.aborted_at,
            "abort_reason": self.abort_reason,
            "rules": [rule.to_dict() for rule in self.rules],
        }


Clock = Callable[[], datetime]


class ConversionRegistry:
    """Versioned conversion registry with transactional changes."""

    def __init__(
        self,
        rules: Optional[list[ConversionRule] | tuple[ConversionRule, ...]] = None,
        *,
        version_id: Optional[str] = None,
        clock: Optional[Clock] = None,
    ) -> None:
        self._clock: Clock = clock or (lambda: datetime.now(timezone.utc))
        initial_rules = (
            tuple(rules)
            if rules is not None
            else (
                ConversionRule(
                    rule_id="rule-celsius-identity",
                    from_unit=CELSIUS,
                    to_unit=CELSIUS,
                    factor=1.0,
                    note="Old device declaration: Celsius raw value is already Celsius.",
                ),
            )
        )
        initial = RegistryVersion(
            version_id=version_id or "reg-v1",
            sequence=1,
            rules=initial_rules,
            created_at=self._now_iso(),
        )
        self._versions: list[RegistryVersion] = [initial]
        self._changes: dict[str, RegistryChange] = {}
        self._current: RegistryVersion = initial

    def _now_iso(self) -> str:
        return self._clock().astimezone(timezone.utc).isoformat()

    @property
    def current_version(self) -> RegistryVersion:
        return self._current

    @property
    def current(self) -> RegistryVersion:
        """The active immutable registry version (alias of ``current_version``)."""

        return self._current

    @property
    def current_version_id(self) -> str:
        return self._current.version_id

    @property
    def version_sequence(self) -> int:
        return self._current.sequence

    @property
    def rules(self) -> tuple[ConversionRule, ...]:
        return self._current.rules

    @property
    def versions(self) -> tuple[RegistryVersion, ...]:
        return tuple(self._versions)

    @property
    def changes(self) -> tuple[RegistryChange, ...]:
        return tuple(self._changes.values())

    def version_by_id(self, version_id: str) -> RegistryVersion:
        for version in self._versions:
            if version.version_id == version_id:
                return version
        raise UnknownUnitError(f"Unknown registry version: {version_id}")

    def change_by_id(self, change_id: str) -> RegistryChange:
        if change_id not in self._changes:
            raise RegistryChangeError(f"Unknown registry change: {change_id}")
        return self._changes[change_id]

    def rule_for(self, unit: Optional[str]) -> ConversionRule:
        rule = self._current.rule_for(unit)
        if rule is None:
            raise UnknownUnitError(
                f"No active conversion rule for unit {unit!r} "
                f"(current version {self._current.version_id})"
            )
        return rule

    def has_rule_for(self, unit: Optional[str]) -> bool:
        return self._current.rule_for(unit) is not None

    def convert(
        self, value: Any, unit: Optional[str], *, to_unit: Optional[str] = None
    ) -> int | float:
        """Convert a raw quantity using the rule active in the current version."""

        rule = self.rule_for(unit)
        if to_unit is not None and normalize_unit(to_unit) != normalize_unit(
            rule.to_unit
        ):
            raise UnknownUnitError(
                f"Rule for {unit!r} converts to {rule.to_unit!r}, not {to_unit!r}"
            )
        return rule.apply(value)

    def binding_for_rule(
        self, rule: ConversionRule, *, registry_version: Optional[str] = None
    ) -> ConversionBinding:
        return ConversionBinding(
            rule_id=rule.rule_id,
            registry_version=registry_version or self._current.version_id,
            from_unit=rule.from_unit,
            to_unit=rule.to_unit,
            factor=rule.factor,
            definition_id=rule.definition_id,
            definition_version=rule.definition_version,
            signature=rule.signature,
        )

    def propose_change(
        self,
        rules: list[ConversionRule] | tuple[ConversionRule, ...],
        *,
        change_id: Optional[str] = None,
        kind: str = "upsert_rules",
    ) -> RegistryChange:
        change_id = change_id or f"change-{uuid.uuid4().hex[:12]}"
        if change_id in self._changes:
            raise RegistryChangeError(f"Registry change already exists: {change_id}")
        change = RegistryChange(
            registry=self,
            change_id=change_id,
            rules=list(rules),
            parent_version_id=self._current.version_id,
            created_at=self._now_iso(),
            kind=kind,
        )
        self._changes[change_id] = change
        return change

    def add_rules(
        self,
        rules: list[ConversionRule] | tuple[ConversionRule, ...],
        *,
        version_id: Optional[str] = None,
        change_id: Optional[str] = None,
    ) -> tuple[RegistryVersion, RegistryChange]:
        """Convenience: propose and immediately commit a rule change."""

        change = self.propose_change(rules, change_id=change_id)
        version = change.commit()
        if version_id is not None:
            version = replace(version, version_id=version_id)
            self._versions[-1] = version
            self._current = version
            change.result_version_id = version_id
        return version, change

    def _commit_change(self, change: RegistryChange) -> RegistryVersion:
        if change.status != RegistryChange.PROPOSED:
            raise RegistryChangeError(
                f"Change {change.change_id} is {change.status}; cannot commit again"
            )
        parent = self.version_by_id(change.parent_version_id)
        merged: dict[tuple[str, str], ConversionRule] = {
            (normalize_unit(rule.from_unit), normalize_unit(rule.to_unit)): rule
            for rule in parent.rules
        }
        for rule in change.rules:
            merged[(normalize_unit(rule.from_unit), normalize_unit(rule.to_unit))] = (
                rule
            )
        # Version ordinals are globally monotonic across the immutable history;
        # rolling the active pointer back must never reuse a version id.
        sequence = max(version.sequence for version in self._versions) + 1
        version_id = f"reg-v{sequence}"
        version = RegistryVersion(
            version_id=version_id,
            sequence=sequence,
            rules=tuple(merged.values()),
            created_at=self._now_iso(),
            change_id=change.change_id,
        )
        self._versions.append(version)
        self._current = version
        change.status = RegistryChange.COMMITTED
        change.result_version_id = version.version_id
        change.committed_at = version.created_at
        return version

    def _abort_change(
        self, change: RegistryChange, reason: Optional[str] = None
    ) -> None:
        if change.status == RegistryChange.ABORTED:
            raise RegistryChangeError(f"Change {change.change_id} is already aborted")
        was_committed = change.status == RegistryChange.COMMITTED
        change.status = RegistryChange.ABORTED
        change.aborted_at = self._now_iso()
        change.abort_reason = reason
        if was_committed:
            # Roll the active pointer back to the parent version.  The committed
            # version stays in history so old bindings remain resolvable.
            self._current = self.version_by_id(change.parent_version_id)

    def revert_to(
        self, version_id: str, *, reason: Optional[str] = None
    ) -> RegistryVersion:
        """Move the active version pointer back to an earlier immutable version."""

        target = self.version_by_id(version_id)
        self._current = target
        return target

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_version_id": self._current.version_id,
            "versions": [version.to_dict() for version in self._versions],
            "changes": [change.to_dict() for change in self._changes.values()],
        }

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, clock: Optional[Clock] = None
    ) -> ConversionRegistry:
        registry = cls(clock=clock)
        versions = [
            RegistryVersion.from_dict(item) for item in data.get("versions", [])
        ]
        if versions:
            registry._versions = versions
            registry._current = registry.version_by_id(
                data.get("current_version_id", versions[-1].version_id)
            )
        for item in data.get("changes", []):
            change = RegistryChange(
                registry=registry,
                change_id=item["change_id"],
                rules=[
                    ConversionRule.from_dict(rule) for rule in item.get("rules", [])
                ],
                parent_version_id=item.get(
                    "parent_version_id", registry._versions[0].version_id
                ),
                created_at=item.get("created_at", ""),
                kind=item.get("kind", "upsert_rules"),
            )
            change.status = item.get("status", RegistryChange.PROPOSED)
            change.result_version_id = item.get("result_version_id")
            change.committed_at = item.get("committed_at")
            change.aborted_at = item.get("aborted_at")
            change.abort_reason = item.get("abort_reason")
            registry._changes[change.change_id] = change
        return registry
