"""Load signed journals, releases, approvals, and artifacts with byte accounting."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from acceptance.canonical import (
    canonical_bytes,
    load_key,
    parse_time,
    sha256_digest,
    verify_document,
)


@dataclass
class ReadMeter:
    """Count bytes actually read from acceptance material."""

    files: dict[str, int] = field(default_factory=dict)

    def read_bytes(self, path: Path) -> bytes:
        raw = path.read_bytes()
        self.files[str(path)] = self.files.get(str(path), 0) + len(raw)
        return raw

    def read_json(self, path: Path) -> Any:
        return json.loads(self.read_bytes(path))

    @property
    def total(self) -> int:
        return sum(self.files.values())

    def summary(self) -> dict[str, Any]:
        return {"totalBytes": self.total, "files": dict(sorted(self.files.items()))}


class MaterialError(ValueError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise MaterialError(message)


def load_key_set(data_dir: Path) -> dict[str, bytes]:
    keys: dict[str, bytes] = {}
    for path in sorted((data_dir / "keys").glob("*.json")):
        key_id = path.stem
        keys[key_id] = load_key(data_dir / "keys", key_id)
    return keys


def load_signed_document(
    path: Path,
    data_dir: Path,
    keys: Mapping[str, bytes],
    meter: ReadMeter,
    expected_kind: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    document = meter.read_json(path)
    signature = document.get("signature")
    _require(isinstance(signature, Mapping), f"{path}: missing signature")
    key_id = signature.get("keyId")
    _require(isinstance(key_id, str) and key_id in keys, f"{path}: unknown key")
    _require(
        signature.get("alg") == "hmac-sha256",
        f"{path}: unsupported signature algorithm",
    )
    _require(
        verify_document(document, keys[key_id]),
        f"{path}: signature verification failed",
    )
    _require(document.get("kind") == expected_kind, f"{path}: wrong document kind")
    signed_at = parse_time(str(signature.get("signedAt")))
    return document, {
        "path": str(path.relative_to(data_dir)),
        "keyId": key_id,
        "signedAt": signed_at,
        "digest": sha256_digest(document),
    }


@dataclass(frozen=True)
class Release:
    release_id: str
    definition_path: Path
    definition_digest: str
    published_at: Any
    withdrawn_at: Any
    errata_of: str | None
    affected_fields: tuple[str, ...]
    signature: Mapping[str, Any]
    root: dict[str, Any]


def load_releases(
    data_dir: Path, keys: Mapping[str, bytes], meter: ReadMeter
) -> dict[str, Release]:
    releases: dict[str, Release] = {}
    for path in sorted((data_dir / "releases").glob("*.json")):
        document, sig = load_signed_document(
            path, data_dir, keys, meter, "definition-release"
        )
        release_id = str(document["releaseId"])
        definition_path = data_dir / str(document["definitionPath"])
        definition_bytes = meter.read_bytes(definition_path)
        digest = sha256_digest(definition_bytes)
        _require(
            digest == document["definitionDigest"],
            f"{release_id}: definition digest does not match",
        )
        root = json.loads(definition_bytes)
        _require(
            root.get("$id") == document.get("canonicalId"),
            f"{release_id}: canonical $id mismatch",
        )
        releases[release_id] = Release(
            release_id=release_id,
            definition_path=definition_path,
            definition_digest=digest,
            published_at=parse_time(document["publishedAt"]),
            withdrawn_at=parse_time(document["withdrawnAt"]),
            errata_of=document.get("errataOf"),
            affected_fields=tuple(document.get("affectedFields", [])),
            signature=sig,
            root=root,
        )
    _require(releases, "no definition releases found")
    return releases


@dataclass(frozen=True)
class Approval:
    approval_id: str
    field: str
    release_id: str
    release_digest: str
    schema_pointer: str
    schema_digest: str
    source_scope: tuple[str, ...]
    valid_from: Any
    valid_until: Any
    approved_at: Any
    authority: str
    signature: Mapping[str, Any]
    raw: Mapping[str, Any]

    def covers_source(self, source: str) -> bool:
        return "*" in self.source_scope or source in self.source_scope


def load_approvals(
    data_dir: Path, keys: Mapping[str, bytes], meter: ReadMeter
) -> dict[str, Approval]:
    approvals: dict[str, Approval] = {}
    for path in sorted((data_dir / "approvals").glob("*.json")):
        document, sig = load_signed_document(
            path, data_dir, keys, meter, "field-approval"
        )
        approval_id = str(document["approvalId"])
        scope = document.get("scope", {})
        sources = scope.get("sources", ["*"])
        _require(isinstance(sources, list) and sources, f"{approval_id}: empty scope")
        approvals[approval_id] = Approval(
            approval_id=approval_id,
            field=str(document["field"]),
            release_id=str(document["releaseId"]),
            release_digest=str(document["releaseDigest"]),
            schema_pointer=str(document["schemaPointer"]),
            schema_digest=str(document["schemaDigest"]),
            source_scope=tuple(str(source) for source in sources),
            valid_from=parse_time(document["validFrom"]),
            valid_until=parse_time(document["validUntil"]),
            approved_at=parse_time(document["approvedAt"]),
            authority=str(document["authority"]),
            signature=sig,
            raw=document,
        )
    _require(approvals, "no field approvals found")
    return approvals


@dataclass
class Journal:
    batch_id: str
    shard_id: str
    sources: tuple[str, ...]
    records: list[dict[str, Any]]
    header_signature: Mapping[str, Any]
    path: Path


def load_journal(
    path: Path,
    keys: Mapping[str, bytes],
    meter: ReadMeter,
    expected_kind: str = "record-shard",
    raw: bytes | None = None,
) -> Journal:
    if raw is None:
        raw = meter.read_bytes(path)
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MaterialError(f"{path}: invalid journal JSON: {exc}") from exc
    signature = document.get("signature")
    _require(isinstance(signature, Mapping), f"{path}: journal is unsigned")
    key_id = signature.get("keyId")
    _require(isinstance(key_id, str) and key_id in keys, f"{path}: unknown signer")
    _require(
        verify_document(document, keys[key_id]),
        f"{path}: journal header signature failed",
    )
    _require(document.get("kind") == expected_kind, f"{path}: wrong journal kind")
    records = document.get("records")
    _require(isinstance(records, list), f"{path}: records missing")
    _require(
        document.get("recordCount") == len(records),
        f"{path}: record count mismatch",
    )
    return Journal(
        batch_id=str(document["batchId"]),
        shard_id=str(document["shardId"]),
        sources=tuple(str(source) for source in document.get("sources", [])),
        records=[dict(record) for record in records],
        header_signature=signature,
        path=path,
    )


def verify_record(record: Mapping[str, Any], keys: Mapping[str, bytes]) -> None:
    signature = record.get("signature")
    _require(isinstance(signature, Mapping), "record missing signature")
    key_id = signature.get("keyId")
    _require(isinstance(key_id, str) and key_id in keys, "record signer unknown")
    _require(
        signature.get("alg") == "hmac-sha256", "record signature algorithm invalid"
    )
    _require(
        verify_document(record, keys[key_id]),
        f"record {record.get('recordId')}: signature verification failed",
    )
    _require(
        record.get("kind") == "signed-record", "record kind invalid"
    )


def release_pointer_value(root: Mapping[str, Any], pointer: str) -> Any:
    if not pointer.startswith("/"):
        raise MaterialError(f"invalid JSON pointer {pointer}")
    current: Any = root
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, Mapping) or token not in current:
            raise MaterialError(f"pointer {pointer} does not resolve")
        current = current[token]
    return current


def pointer_digest(root: Mapping[str, Any], pointer: str) -> str:
    return sha256_digest(canonical_bytes(release_pointer_value(root, pointer)))
