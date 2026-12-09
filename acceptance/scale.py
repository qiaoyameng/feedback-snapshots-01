"""Sharded signed-journal reader with an auditable byte-read meter."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from acceptance.canonical import sha256_digest, verify_document
from acceptance.material import Journal, ReadMeter, load_journal, verify_record


class BatchError(ValueError):
    pass


@dataclass
class ShardIndex:
    batch_id: str
    record_count: int
    shard_count: int
    shards: list[dict[str, Any]]
    full_batch_bytes: int


def load_index(data_dir: Path, keys: Mapping[str, bytes], meter: ReadMeter) -> ShardIndex:
    path = data_dir / "batch-index.json"
    document = meter.read_json(path)
    signature = document.get("signature")
    if not isinstance(signature, Mapping) or signature.get("keyId") not in keys:
        raise BatchError("batch index signature is invalid")
    if not verify_document(document, keys[signature["keyId"]]):
        raise BatchError("batch index signature verification failed")
    if document.get("kind") != "shard-index":
        raise BatchError("batch index has the wrong kind")
    shards = document.get("shards")
    if not isinstance(shards, list) or not shards:
        raise BatchError("batch index has no shards")
    return ShardIndex(
        batch_id=str(document["batchId"]),
        record_count=int(document["recordCount"]),
        shard_count=int(document["shardCount"]),
        shards=[dict(item) for item in shards],
        full_batch_bytes=int(document["fullBatchBytes"]),
    )


@dataclass
class IncrementalResult:
    source: str
    touched_shards: list[dict[str, Any]]
    records_read: int
    pending_record_ids: list[str]
    read_bytes: int
    full_batch_bytes: int
    ratio: float
    pending_items: list[dict[str, Any]] = field(default_factory=list)
    files: dict[str, int] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "recordsRead": self.records_read,
            "pendingRecordIds": self.pending_record_ids,
            "pendingItems": self.pending_items,
            "shardsRead": [item["path"] for item in self.touched_shards],
            "readBytes": self.read_bytes,
            "fullBatchBytes": self.full_batch_bytes,
            "readFraction": round(self.ratio, 6),
            "files": self.files,
        }


def _check_shard_digest(data_dir: Path, shard: Mapping[str, Any]) -> None:
    path = data_dir / str(shard["path"])
    digest = sha256_digest(path.read_bytes())
    if digest != shard["sha256"]:
        raise BatchError(f"{path}: shard digest does not match the index")


def incremental_audit(
    source: str,
    data_dir: Path,
    keys: Mapping[str, bytes],
    index: ShardIndex,
    meter: ReadMeter,
    pending_field_count: int = 2,
) -> IncrementalResult:
    """Open only shards whose signed index names the target source.

    The full-batch byte count comes from the signed index; non-matching shard
    files are never opened, so the meter reflects the real verification reads.
    """
    matching = [item for item in index.shards if item.get("source") == source]
    if not matching:
        raise BatchError(f"source {source!r} has no shard in this batch")

    full_batch_bytes = index.full_batch_bytes
    opened: list[dict[str, Any]] = []
    pending: list[str] = []
    pending_fields: list[dict[str, Any]] = []
    records_read = 0
    for shard in matching:
        path = data_dir / str(shard["path"]).replace("data/", "", 1)
        raw = meter.read_bytes(path)
        if sha256_digest(raw) != shard["sha256"]:
            raise BatchError(f"{path}: shard digest mismatch")
        journal = load_journal(path, keys, meter, raw=raw)
        if journal.batch_id != index.batch_id:
            raise BatchError(f"{path}: batch id mismatch")
        records_read += len(journal.records)
        for record in journal.records:
            verify_record(record, keys)
            pending_fields_for_record = record.get("pendingFields", [])
            if record.get("status") == "pending":
                pending.append(record["recordId"])
                pending_fields.append(
                    {
                        "recordId": record["recordId"],
                        "source": record["source"],
                        "fields": list(pending_fields_for_record),
                    }
                )
                if len(pending_fields_for_record) != pending_field_count:
                    raise BatchError(
                        f"{record['recordId']}: expected {pending_field_count} "
                        f"pending fields, found {len(pending_fields_for_record)}"
                    )
        opened.append(shard)

    return IncrementalResult(
        source=source,
        touched_shards=opened,
        records_read=records_read,
        pending_record_ids=pending,
        pending_items=pending_fields,
        read_bytes=meter.total,
        full_batch_bytes=full_batch_bytes,
        ratio=(meter.total / full_batch_bytes) if full_batch_bytes else 1.0,
        files=meter.summary()["files"],
    )


def index_integrity(data_dir: Path, index: ShardIndex) -> dict[str, Any]:
    total = 0
    for shard in index.shards:
        path = data_dir / str(shard["path"]).replace("data/", "", 1)
        raw = path.read_bytes()
        total += len(raw)
        if sha256_digest(raw) != shard["sha256"]:
            raise BatchError(f"{path}: digest mismatch")
    if total != index.full_batch_bytes:
        raise BatchError("full batch byte count does not match the index")
    return {"shards": len(index.shards), "bytes": total}
