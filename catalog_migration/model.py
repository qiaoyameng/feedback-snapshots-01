"""Manifest data model, loading and validation for the migration checklist."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA = "catalog-migration-manifest/1"


class ManifestError(ValueError):
    """Raised when the migration manifest is missing required structure."""


@dataclass(frozen=True)
class ParentSpec:
    key: str
    label: str
    jmes_collection: str
    jsonpath_collection: str


@dataclass(frozen=True)
class FragmentSpec:
    xpath: str
    fragment_index: int = 0
    selector_engine: str = "parsel-xpath"
    decode: str = ""
    decoy_selectors: tuple[str, ...] = ()
    warning: str = ""


@dataclass(frozen=True)
class FieldSpec:
    name: str
    old_query: str
    new_query: str
    relative_old: str | None = None
    relative_new: str | None = None
    scope: str = "document_projection"
    null_sensitive: bool = False
    edge_notes: str = ""

    @property
    def parent_old_query(self) -> str:
        if self.relative_old is not None:
            return self.relative_old
        return _relative_jmes(self.old_query)

    @property
    def parent_new_query(self) -> str:
        if self.relative_new is not None:
            return self.relative_new
        return _relative_jsonpath(self.new_query)


@dataclass(frozen=True)
class ConfigSpec:
    id: str
    title: str
    record: str
    source_kind: str
    receiver: str
    parent: ParentSpec
    fields: tuple[FieldSpec, ...]
    migration_round: int = 1
    fragment: FragmentSpec | None = None
    review_note: str = ""


@dataclass(frozen=True)
class Manifest:
    schema: str
    title: str
    updated: str
    owner: str
    configs: tuple[ConfigSpec, ...]
    receiver_profiles: dict[str, dict[str, str]]
    backend_precedence: tuple[dict[str, Any], ...]
    review_policy: dict[str, Any]
    edge_record: str
    base_dir: Path
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def config(self, config_id: str) -> ConfigSpec:
        for config in self.configs:
            if config.id == config_id:
                return config
        raise KeyError(f"unknown config id: {config_id}")

    def record_path(self, relative: str) -> Path:
        return self.base_dir / relative


def _relative_jmes(document_query: str) -> str:
    """Strip a leading ``collection[*].`` projection prefix from a JMESPath query.

    The manifest usually supplies explicit relative queries; this fallback keeps
    the model usable for simple ``products[*].field`` projections.
    """
    query = document_query.strip()
    marker = "[*]."
    if marker in query:
        return query.split(marker, 1)[1]
    return query


def _relative_jsonpath(document_query: str) -> str:
    """Strip a leading ``$.collection[*]`` wildcard prefix from a JSONPath query."""
    query = document_query.strip()
    prefix = "$."
    if query.startswith(prefix):
        rest = query[len(prefix) :]
        marker = "[*]."
        if marker in rest:
            return "$." + rest.split(marker, 1)[1]
        if rest.endswith("[*]"):
            return "$"
    return query


def _require(mapping: dict[str, Any], key: str, context: str) -> Any:
    if key not in mapping or mapping[key] in (None, ""):
        raise ManifestError(f"missing required key {key!r} in {context}")
    return mapping[key]


def _parse_field(raw_field: dict[str, Any], context: str) -> FieldSpec:
    name = _require(raw_field, "name", context)
    old_query = _require(raw_field, "old_query", f"{context}.{name}")
    new_query = _require(raw_field, "new_query", f"{context}.{name}")
    scope = raw_field.get("scope", "document_projection")
    if scope not in {"document_projection", "document_filter"}:
        raise ManifestError(f"unsupported field scope {scope!r} for {context}.{name}")
    return FieldSpec(
        name=name,
        old_query=old_query,
        new_query=new_query,
        relative_old=raw_field.get("relative_old"),
        relative_new=raw_field.get("relative_new"),
        scope=scope,
        null_sensitive=bool(raw_field.get("null_sensitive", False)),
        edge_notes=str(raw_field.get("edge_notes", "")),
    )


def _parse_config(raw_config: dict[str, Any], index: int) -> ConfigSpec:
    context = f"configs[{index}]"
    config_id = _require(raw_config, "id", context)
    title = _require(raw_config, "title", context)
    record = _require(raw_config, "record", f"{context}({config_id})")
    source_kind = _require(raw_config, "source_kind", f"{context}({config_id})")
    if source_kind not in {"json", "html_embedded_json"}:
        raise ManifestError(f"unsupported source_kind {source_kind!r} for {config_id}")
    receiver = _require(raw_config, "receiver", f"{context}({config_id})")

    raw_parent = _require(raw_config, "parent", f"{context}({config_id})")
    parent = ParentSpec(
        key=str(_require(raw_parent, "key", f"{context}({config_id}).parent")),
        label=str(raw_parent.get("label", "")),
        jmes_collection=str(
            _require(raw_parent, "jmes_collection", f"{context}({config_id}).parent")
        ),
        jsonpath_collection=str(
            _require(
                raw_parent,
                "jsonpath_collection",
                f"{context}({config_id}).parent",
            )
        ),
    )

    raw_fields = _require(raw_config, "fields", f"{context}({config_id})")
    if not isinstance(raw_fields, list) or not raw_fields:
        raise ManifestError(f"config {config_id} must declare at least one field")
    fields = tuple(
        _parse_field(raw_field, f"{context}({config_id}).fields[{field_index}]")
        for field_index, raw_field in enumerate(raw_fields)
    )

    fragment = None
    raw_fragment = raw_config.get("fragment")
    if raw_fragment is not None:
        fragment = FragmentSpec(
            xpath=str(
                _require(
                    raw_fragment,
                    "xpath",
                    f"{context}({config_id}).fragment",
                )
            ),
            fragment_index=int(raw_fragment.get("fragment_index", 0)),
            selector_engine=str(raw_fragment.get("selector_engine", "parsel-xpath")),
            decode=str(raw_fragment.get("decode", "")),
            decoy_selectors=tuple(raw_fragment.get("decoy_selectors", [])),
            warning=str(raw_fragment.get("warning", "")),
        )

    return ConfigSpec(
        id=config_id,
        title=title,
        record=record,
        source_kind=source_kind,
        receiver=receiver,
        parent=parent,
        fields=fields,
        migration_round=int(raw_config.get("migration_round", 1)),
        fragment=fragment,
        review_note=str(raw_config.get("review_note", "")),
    )


def load_manifest(path: str | Path) -> Manifest:
    """Load and validate the migration checklist at ``path``."""
    manifest_path = Path(path).resolve()
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ManifestError(
            f"invalid manifest JSON {manifest_path}: {error}"
        ) from error
    if not isinstance(raw, dict):
        raise ManifestError("manifest root must be a JSON object")
    schema = raw.get("schema")
    if schema != MANIFEST_SCHEMA:
        raise ManifestError(
            f"unsupported manifest schema {schema!r}, expected {MANIFEST_SCHEMA!r}"
        )

    raw_configs = raw.get("configs")
    if not isinstance(raw_configs, list) or not raw_configs:
        raise ManifestError("manifest must contain a non-empty 'configs' list")
    configs = tuple(
        _parse_config(raw_config, index) for index, raw_config in enumerate(raw_configs)
    )
    ids = [config.id for config in configs]
    if len(set(ids)) != len(ids):
        raise ManifestError(f"duplicate config ids: {ids}")

    edge_suite = raw.get("edge_suite", {})
    edge_record = str(edge_suite.get("record", "records/edge_cases.json"))

    return Manifest(
        schema=schema,
        title=str(raw.get("title", "catalog migration manifest")),
        updated=str(raw.get("updated", "")),
        owner=str(raw.get("owner", "")),
        configs=configs,
        receiver_profiles={
            str(name): dict(profile)
            for name, profile in raw.get("receiver_profiles", {}).items()
        },
        backend_precedence=tuple(raw.get("backend_precedence", [])),
        review_policy=dict(raw.get("review_policy", {})),
        edge_record=edge_record,
        base_dir=manifest_path.parent,
        raw=raw,
    )
