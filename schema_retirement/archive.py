"""On-disk format for the local archive.

The archive is intentionally simple and append-oriented:

``catalog.json``
    Consumer contracts, approved schema ranges, cold volumes, and lane weights.
``volumes/<volume>.jsonl.gz``
    One gzip-compressed JSONL file per volume.  Each line is one stored
    CloudEvent.  Volumes are sealed append-only files: later lines never rewrite
    earlier ones.
``receipts.jsonl``
    Append-only receipt log.  Field evidence is tracked separately in
    ``receipt-provenance.jsonl`` so a receipt can be incumbent, re-covering, or
    a late cancellation over the same range.

Nothing in this package imports the archive generator; the reader only trusts
file content.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from . import meter

CATALOG = "catalog.json"
RECEIPTS = "receipts.jsonl"
RECEIPT_PROVENANCE = "receipt-provenance.jsonl"
VOLUMES_DIR = "volumes"


class ArchiveError(Exception):
    """Raised for malformed archive metadata or volume content."""


@dataclass(frozen=True)
class VolumeMeta:
    name: str
    consumer: str
    site: str
    stream: str
    lane: str
    epoch: str
    retention_class: str
    event_count: int
    compressed_size: int
    raw_size: int
    sha256: str


@dataclass(frozen=True)
class ConsumerMeta:
    consumer: str
    signed_version: str
    approved_from: str
    approved_until: str
    lanes: tuple[str, ...]
    notes: str


@dataclass(frozen=True)
class Catalog:
    generated_at: str
    consumers: dict[str, ConsumerMeta]
    volumes: dict[str, VolumeMeta]

    @classmethod
    def load(cls, root: Path | str) -> "Catalog":
        root = Path(root)
        path = root / CATALOG
        payload = json.loads(path.read_text(encoding="utf-8"))
        consumers = {}
        for raw in payload["consumers"]:
            meta = ConsumerMeta(
                consumer=raw["consumer"],
                signed_version=raw["signed_version"],
                approved_from=raw["approved_from"],
                approved_until=raw["approved_until"],
                lanes=tuple(raw["lanes"]),
                notes=raw.get("notes", ""),
            )
            consumers[meta.consumer] = meta
        volumes = {}
        for raw in payload["volumes"]:
            name = raw["name"]
            volumes[name] = VolumeMeta(
                name=name,
                consumer=raw["consumer"],
                site=raw["site"],
                stream=raw["stream"],
                lane=raw["lane"],
                epoch=raw["epoch"],
                retention_class=raw["retention_class"],
                event_count=raw["event_count"],
                compressed_size=raw["compressed_size"],
                raw_size=raw["raw_size"],
                sha256=raw["sha256"],
            )
        return cls(
            generated_at=payload["generated_at"],
            consumers=consumers,
            volumes=volumes,
        )

    def volume_path(self, root: Path | str, meta: VolumeMeta) -> Path:
        return Path(root) / VOLUMES_DIR / f"{meta.name}.jsonl.gz"

    def iter_volumes(
        self, *, consumer: str | None = None, lane: str | None = None
    ) -> Iterator[VolumeMeta]:
        for meta in sorted(self.volumes.values(), key=lambda v: v.name):
            if consumer is not None and meta.consumer != consumer:
                continue
            if lane is not None and meta.lane != lane:
                continue
            yield meta


def iter_volume_lines(
    root: Path | str, meta: VolumeMeta, *, max_lines: int | None = None
) -> Iterator[str]:
    """Stream decompressed lines without ever loading the whole volume."""

    path = Path(root) / VOLUMES_DIR / f"{meta.name}.jsonl.gz"
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for index, line in enumerate(handle):
            if max_lines is not None and index >= max_lines:
                break
            yield line


def volume_digest(root: Path | str, meta: VolumeMeta) -> str:
    """Recompute the on-disk digest so metadata drift cannot hide a change."""

    path = Path(root) / VOLUMES_DIR / f"{meta.name}.jsonl.gz"
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    consumer: str
    site: str
    subject: str
    kind: str
    range_start: str
    range_end: str
    recorded_at: str
    schema_version: str
    generation: str = field(compare=False)
    signed_at: str | None = None
    evidence_kind: str | None = None


def _parse_receipt(raw: dict[str, Any], *, generation: str) -> Receipt:
    data = raw.get("data")
    if not isinstance(data, dict):
        raise ArchiveError(f"receipt {raw.get('id')!r} has no structured data")
    try:
        return Receipt(
            receipt_id=raw["id"],
            consumer=raw["consumer"],
            site=raw["site"],
            subject=raw["subject"],
            kind=data["kind"],
            range_start=data["range_start"],
            range_end=data["range_end"],
            recorded_at=data["recorded_at"],
            schema_version=data["schema_version"],
            generation=generation,
            signed_at=raw.get("signed_at"),
        )
    except KeyError as exc:
        raise ArchiveError(f"receipt {raw.get('id')!r} is missing {exc}") from exc


def load_receipts(root: Path | str) -> tuple[list[Receipt], list[Receipt]]:
    """Load receipt envelopes with both SDK generations.

    Returns ``(compat_rows, core_rows)``.  The caller compares them before
    trusting the log; a disagreement is a hard error.
    """

    from .sdkread import ReadError, read_both

    root = Path(root)
    path = root / RECEIPTS
    compat_rows: list[Receipt] = []
    core_rows: list[Receipt] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            meter.count("receipts", len(text.encode("utf-8")))
            raw = json.loads(text)
            event = read_both(text)
            compat_rows.append(_parse_receipt(raw, generation="compat"))
            core_rows.append(_parse_receipt(raw, generation="core"))
            if event[0].extension("consumer") != raw["consumer"]:
                raise ArchiveError(
                    f"consumer extension mismatch on receipt {raw['id']!r}"
                )
    return compat_rows, core_rows


def load_provenance(root: Path | str) -> dict[str, dict[str, Any]]:
    root = Path(root)
    path = root / RECEIPT_PROVENANCE
    rows: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            meter.count("provenance", len(text.encode("utf-8")))
            raw = json.loads(text)
            rows[raw["receipt_id"]] = raw
    return rows
