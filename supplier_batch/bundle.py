"""Import bundle (small batches / blocks) parsing and content digesting.

The supplier delivers one import file per stable file id and content version.
The file is a JSON envelope containing an ordered list of blocks; each block
has a stable block id and a content summary (SHA-256 of the canonical JSON of
its rows). The digest is the identity used for cross-version block reuse and
for verifying a delivered block against the version manifest.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import BundleFormatError


def canonical_json(payload: Any) -> str:
    """Return the deterministic JSON string used for digests and raw archives."""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def digest_content(content: Any) -> str:
    """SHA-256 hex digest of the canonical representation of a block's content."""
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def short_digest(digest: str, length: int = 12) -> str:
    return digest[:length]


@dataclass(frozen=True)
class BlockSpec:
    """One small batch inside an import bundle."""

    block_id: str
    digest: str
    rows: list[dict[str, Any]]

    @property
    def content_digest(self) -> str:
        return digest_content(self.rows)


@dataclass
class Bundle:
    """A parsed supplier import file for one (file_id, version) edition."""

    path: Path
    file_id: str
    version: str
    blocks: list[BlockSpec] = field(default_factory=list)
    raw_bytes: bytes = b""
    manifest_digest: str | None = None

    def block(self, block_id: str) -> BlockSpec:
        for block in self.blocks:
            if block.block_id == block_id:
                return block
        raise KeyError(f"block {block_id!r} not found in {self.file_id}/{self.version}")

    @property
    def block_order(self) -> list[str]:
        return [block.block_id for block in self.blocks]

    @property
    def expected_digests(self) -> dict[str, str]:
        return {block.block_id: block.digest for block in self.blocks}

    def verify(self) -> None:
        """Verify every declared block digest against its recomputed content."""
        for block in self.blocks:
            actual = block.content_digest
            if actual != block.digest:
                raise BundleFormatError(
                    f"bundle {self.file_id}/{self.version} block {block.block_id!r} "
                    f"declares digest {block.digest[:12]} but content hashes to {actual[:12]}"
                )


def parse_bundle_bytes(data: bytes, source: str | Path = "<bytes>") -> Bundle:
    try:
        envelope = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleFormatError(
            f"import file {source} is not valid UTF-8 JSON: {exc}"
        ) from exc
    if not isinstance(envelope, dict):
        raise BundleFormatError(f"import file {source} must be a JSON object envelope")
    file_id = envelope.get("file_id")
    version = envelope.get("version")
    raw_blocks = envelope.get("blocks")
    if not isinstance(file_id, str) or not file_id:
        raise BundleFormatError(f"import file {source} is missing a stable 'file_id'")
    if not isinstance(version, str) or not version:
        raise BundleFormatError(f"import file {source} is missing a content 'version'")
    if not isinstance(raw_blocks, list) or not raw_blocks:
        raise BundleFormatError(
            f"import file {source} must contain a non-empty 'blocks' list"
        )

    blocks: list[BlockSpec] = []
    seen: set[str] = set()
    for index, raw_block in enumerate(raw_blocks):
        if not isinstance(raw_block, dict):
            raise BundleFormatError(f"block #{index} in {source} must be an object")
        block_id = raw_block.get("block_id")
        if not isinstance(block_id, str) or not block_id:
            raise BundleFormatError(f"block #{index} in {source} is missing 'block_id'")
        if block_id in seen:
            raise BundleFormatError(f"duplicate block_id {block_id!r} in {source}")
        seen.add(block_id)
        rows = raw_block.get("rows")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise BundleFormatError(
                f"block {block_id!r} in {source} must contain a 'rows' list of objects"
            )
        declared = raw_block.get("digest")
        computed = digest_content(rows)
        digest = declared if isinstance(declared, str) and declared else computed
        blocks.append(BlockSpec(block_id=block_id, digest=digest, rows=rows))

    manifest_digest = envelope.get("manifest_digest")
    bundle = Bundle(
        path=Path(source) if not isinstance(source, Path) else source,
        file_id=file_id,
        version=version,
        blocks=blocks,
        raw_bytes=data,
        manifest_digest=manifest_digest if isinstance(manifest_digest, str) else None,
    )
    bundle.verify()
    return bundle


def load_bundle(path: str | Path) -> Bundle:
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise BundleFormatError(f"cannot read import file {path}: {exc}") from exc
    return parse_bundle_bytes(data, source=path)


def build_bundle_dict(
    file_id: str, version: str, blocks: dict[str, list[dict[str, Any]]]
) -> dict:
    """Build a bundle envelope with correct content digests for each block."""
    return {
        "file_id": file_id,
        "version": version,
        "kind": "supplier-import-bundle",
        "blocks": [
            {"block_id": block_id, "digest": digest_content(rows), "rows": rows}
            for block_id, rows in blocks.items()
        ],
    }


def write_bundle(
    path: str | Path, file_id: str, version: str, blocks: dict[str, list[dict]]
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    envelope = build_bundle_dict(file_id, version, blocks)
    path.write_text(
        json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return path
