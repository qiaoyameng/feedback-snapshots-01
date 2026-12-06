"""Immutable snapshot of values published by the OLD JMESPath configuration.

The parallel replay writes a snapshot of what the legacy version publishes per
config/field/parent. Reopening the old configuration later and re-running the
same old queries reproduces the snapshot, giving a checkable audit baseline
(``verify-snapshot``). Input manifests and records are hashed into the snapshot.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jmespath

from catalog_migration.backends import jmespath_version
from catalog_migration.fragments import load_record
from catalog_migration.model import Manifest, load_manifest
from catalog_migration.policy import ACTION_SET

SNAPSHOT_SCHEMA = "catalog-migration-published-snapshot/1"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _old_scalar_action(raw_value: Any, profile: dict[str, str]) -> str:
    if raw_value is None:
        return profile.get("on_missing", "preserve")
    return ACTION_SET


def compute_old_published(
    manifest: Manifest, records_root: Path
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Re-run every OLD query and return deterministic published entries."""
    entries: list[dict[str, Any]] = []
    record_hashes: dict[str, str] = {}
    jmes_version = jmespath_version()

    for config in manifest.configs:
        bundle = load_record(config, records_root)
        record_hashes[config.record] = sha256_file(bundle.path)
        profile = manifest.receiver_profiles.get(
            config.receiver,
            {"on_missing": "preserve", "on_explicit_null": "clear", "on_value": "set"},
        )

        for field in config.fields:
            if field.scope == "document_filter":
                values = jmespath.search(field.old_query, bundle.data)
                entries.append(
                    {
                        "config_id": config.id,
                        "field": field.name,
                        "scope": "document_filter",
                        "parent_key": None,
                        "query_version": "jmespath",
                        "backend": f"jmespath-{jmes_version}"
                        if jmes_version
                        else "jmespath",
                        "old_query": field.old_query,
                        "action": ACTION_SET,
                        "value": values
                        if isinstance(values, list)
                        else ([] if values is None else [values]),
                    }
                )
                continue

        parents = jmespath.search(config.parent.jmes_collection, bundle.data)
        if not isinstance(parents, list):
            continue
        for parent in parents:
            key = parent.get(config.parent.key) if isinstance(parent, dict) else None
            for field in config.fields:
                if field.scope == "document_filter":
                    continue
                raw_value = jmespath.search(field.parent_old_query, parent)
                action = _old_scalar_action(raw_value, profile)
                entries.append(
                    {
                        "config_id": config.id,
                        "field": field.name,
                        "scope": "parent_scoped",
                        "parent_key": key,
                        "query_version": "jmespath",
                        "backend": f"jmespath-{jmes_version}"
                        if jmes_version
                        else "jmespath",
                        "old_query": field.old_query,
                        "relative_query": field.parent_old_query,
                        "action": action,
                        "published_value": raw_value if action == ACTION_SET else None,
                        "raw_old_result": raw_value,
                    }
                )

    entries.sort(
        key=lambda entry: (
            str(entry["config_id"]),
            str(entry["field"]),
            entry.get("scope", ""),
            str(entry["parent_key"]),
        )
    )
    return entries, record_hashes


def build_snapshot(
    manifest: Manifest,
    records_root: Path,
    environment: dict[str, Any],
    run_id: str,
    created_at: str | None = None,
) -> dict[str, Any]:
    entries, record_hashes = compute_old_published(manifest, records_root)
    manifest_hash = hashlib.sha256(
        canonical_json(manifest.raw).encode("utf-8")
    ).hexdigest()
    return {
        "snapshot_schema": SNAPSHOT_SCHEMA,
        "run_id": run_id,
        "created_at": created_at or datetime.now(UTC).isoformat(),
        "manifest_path": str(manifest.base_dir / "manifest.json"),
        "manifest_sha256": manifest_hash,
        "record_sha256": record_hashes,
        "environment": environment,
        "entry_count": len(entries),
        "entries": entries,
    }


def write_snapshot(snapshot: dict[str, Any], output_path: Path) -> None:
    output_path.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )


def verify_snapshot(
    snapshot_path: str | Path,
    manifest_path: str | Path,
    records_root: str | Path | None = None,
) -> dict[str, Any]:
    """Re-open the old configuration and compare against a stored snapshot."""
    snapshot_file = Path(snapshot_path).resolve()
    snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
    manifest_file = Path(manifest_path).resolve()
    manifest = load_manifest(manifest_file)
    root = Path(records_root).resolve() if records_root else manifest.base_dir

    recomputed_entries, record_hashes = compute_old_published(manifest, root)
    stored_entries = snapshot.get("entries", [])
    mismatches: list[dict[str, Any]] = []

    if len(stored_entries) != len(recomputed_entries):
        mismatches.append(
            {
                "kind": "entry_count",
                "stored": len(stored_entries),
                "recomputed": len(recomputed_entries),
            }
        )

    stored_canonical = [canonical_json(entry) for entry in stored_entries]
    recomputed_canonical = [canonical_json(entry) for entry in recomputed_entries]
    for index, (stored, recomputed) in enumerate(
        zip(stored_canonical, recomputed_canonical, strict=False)
    ):
        if stored != recomputed:
            mismatches.append(
                {
                    "kind": "entry_diff",
                    "index": index,
                    "stored_entry": stored_entries[index]
                    if index < len(stored_entries)
                    else None,
                    "recomputed_entry": recomputed_entries[index]
                    if index < len(recomputed_entries)
                    else None,
                }
            )

    for record_name, digest in record_hashes.items():
        if snapshot.get("record_sha256", {}).get(record_name) not in {None, digest}:
            mismatches.append(
                {
                    "kind": "record_hash_mismatch",
                    "record": record_name,
                    "stored": snapshot["record_sha256"].get(record_name),
                    "recomputed": digest,
                }
            )

    return {
        "ok": not mismatches,
        "snapshot_path": str(snapshot_file),
        "manifest_path": str(manifest_file),
        "entry_count": len(recomputed_entries),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:20],
    }
