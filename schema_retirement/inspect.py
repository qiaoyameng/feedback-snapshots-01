"""Per-volume inspection and cold-read verification.

The expensive step is a *cold read*: decompress and parse every line of every
old-schema volume with both SDK generations.  Inspection is checkpointed per
volume so a killed process can resume without re-billing bytes already read.
Verdicts, however, are recomputed from durable receipts and catalog on every
run, so appending one receipt never requires a cold rescan.

Checkpoint reuse is authorised by file identity (stored size and mtime), never
by reading the archive again.  A changed or replaced volume falls back to a
full cold read, which is itself resumable.

Every cold-read volume is verified, including volumes outside signed coverage:
"can this old volume still be replayed?" is a property of the bytes, not of the
receipt ledger.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from . import meter
from .archive import Catalog, VolumeMeta
from .sdkread import ReadError, read_both

FILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class InspectionError(Exception):
    """Raised when volume metadata is unsafe."""


@dataclass
class VolumeInspection:
    name: str
    consumer: str
    lane: str
    epoch: str
    sha256: str
    status: str = "pending"
    reason: str | None = None
    event_count: int | None = None
    cold_read: bool = False
    cold_bytes: int = 0
    size: int = 0
    mtime_ns: int = 0
    inode: int = 0
    schemas: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "consumer": self.consumer,
            "lane": self.lane,
            "epoch": self.epoch,
            "sha256": self.sha256,
            "status": self.status,
            "reason": self.reason,
            "event_count": self.event_count,
            "cold_read": self.cold_read,
            "cold_bytes": self.cold_bytes,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "inode": self.inode,
            "schemas": self.schemas,
            "dependencies": self.dependencies,
            "checks": self.checks,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "VolumeInspection":
        return cls(
            name=raw["name"],
            consumer=raw["consumer"],
            lane=raw["lane"],
            epoch=raw["epoch"],
            sha256=raw["sha256"],
            status=raw["status"],
            reason=raw.get("reason"),
            event_count=raw.get("event_count"),
            cold_read=raw.get("cold_read", False),
            cold_bytes=raw.get("cold_bytes", 0),
            size=raw.get("size", 0),
            mtime_ns=raw.get("mtime_ns", 0),
            inode=raw.get("inode", 0),
            schemas=list(raw.get("schemas", [])),
            dependencies=list(raw.get("dependencies", [])),
            checks=list(raw.get("checks", [])),
        )


@dataclass
class InspectionStore:
    """Durable checkpoint: append one complete JSON line and fsync per volume."""

    path: Path
    entries: dict[str, VolumeInspection] = field(default_factory=dict)
    malformed_tail: bool = False

    @classmethod
    def load(cls, path: Path) -> "InspectionStore":
        store = cls(path=path)
        if not path.exists():
            return store
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    raw = json.loads(text)
                except json.JSONDecodeError:
                    # A process killed mid-append may leave one torn line.  Its
                    # volume will simply be inspected again.
                    store.malformed_tail = True
                    continue
                store.entries[raw["name"]] = VolumeInspection.from_dict(raw)
        return store

    def get(self, name: str) -> VolumeInspection | None:
        return self.entries.get(name)

    def put(self, inspection: VolumeInspection) -> None:
        self.entries[inspection.name] = inspection
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(inspection.to_dict(), sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def reusable(
    entry: VolumeInspection | None,
    meta: VolumeMeta,
    path: Path,
    *,
    verify_cold: bool,
) -> bool:
    """Decide whether a checkpoint can stand without reading archive bytes."""

    if entry is None or not path.exists():
        return False
    if entry.sha256 != meta.sha256:
        return False
    stat = path.stat()
    if (
        entry.size != stat.st_size
        or entry.mtime_ns != stat.st_mtime_ns
        or entry.inode != stat.st_ino
    ):
        return False
    if entry.cold_bytes > meta.raw_size:
        return False
    if meta.lane == "hot":
        return entry.status == "hot"
    if entry.status == "verified":
        return verify_cold and entry.cold_read
    if entry.status == "blocked":
        return True
    if entry.status == "verified-metadata":
        return not verify_cold
    return False


def _sha256_file(path: Path, source: str) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            meter.count(source, len(chunk))
            digest.update(chunk)
    return digest.hexdigest()


def inspect_volume(
    root: Path,
    catalog: Catalog,
    meta: VolumeMeta,
    *,
    verify_cold: bool,
) -> VolumeInspection:
    """Read one volume, optionally paying for a full cold read."""

    if not FILE_NAME_RE.match(meta.name):
        raise InspectionError(f"catalog volume name is unsafe: {meta.name!r}")
    inspection = VolumeInspection(
        name=meta.name,
        consumer=meta.consumer,
        lane=meta.lane,
        epoch=meta.epoch,
        sha256=meta.sha256,
    )
    path = catalog.volume_path(root, meta)
    if not path.exists():
        inspection.status = "blocked"
        inspection.reason = "volume object is missing from cold storage"
        return inspection
    stat = path.stat()
    inspection.size = stat.st_size
    inspection.mtime_ns = stat.st_mtime_ns
    inspection.inode = stat.st_ino

    actual = _sha256_file(path, "volume_seal")
    if actual != meta.sha256:
        inspection.status = "blocked"
        inspection.reason = "stored bytes do not match catalog seal"
        return inspection

    if meta.lane == "hot":
        inspection.status = "hot"
        inspection.reason = "online lane; not an old-schema archive"
        return inspection

    if not verify_cold:
        inspection.status = "verified-metadata"
        inspection.reason = "seal matches; cold read not requested"
        return inspection

    try:
        lines = 0
        for line in _iter_gzip_lines(path):
            if not line.strip():
                continue
            _, core = read_both(line)
            if core.schema and core.schema not in inspection.schemas:
                inspection.schemas.append(core.schema)
            dependencies = core.data.get("replay_dependencies") if isinstance(core.data, dict) else None
            if dependencies:
                for item in dependencies:
                    name = str(item)
                    if name not in inspection.dependencies:
                        inspection.dependencies.append(name)
            lines += 1
            if lines > meta.event_count:
                break
    except (ReadError, OSError, gzip.BadGzipFile, EOFError) as exc:
        inspection.status = "blocked"
        inspection.reason = f"cold read failed: {exc}"
        inspection.cold_read = True
        return inspection

    inspection.event_count = lines
    inspection.cold_read = True
    inspection.cold_bytes = meta.compressed_size
    inspection.checks.extend(["sha256", "both-sdk-parse"])
    if lines != meta.event_count:
        inspection.status = "blocked"
        inspection.reason = (
            f"cold read found {lines} events, catalog claims {meta.event_count}"
        )
        return inspection
    inspection.status = "verified"
    inspection.reason = "cold read parsed every event with both SDK generations"
    return inspection


def _iter_gzip_lines(path: Path):
    """Stream a gzip volume, metering stored bytes as gzip consumes them.

    Python's gzip reader does not expose per-chunk compressed offsets, so the
    whole stored object is billed once when it is opened.  This is an upper
    bound on archive bytes touched and keeps the incremental-cost comparison
    conservative.
    """

    meter.count("cold_read", path.stat().st_size)
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        yield from handle


def discover_hidden_volumes(root: Path, catalog: Catalog) -> list[dict[str, Any]]:
    """Find files in ``volumes/`` that no catalog entry accounts for.

    An unlisted file containing archive events is a hidden replay dependency.
    An unlisted file that is empty and unreferenced is reported but inert.
    Files outside the known naming pattern are refused, not skipped.
    """

    volume_dir = Path(root) / "volumes"
    known = {meta.name for meta in catalog.volumes.values()}
    findings: list[dict[str, Any]] = []
    for path in sorted(volume_dir.iterdir()):
        if not path.is_file():
            continue
        stem = path.name.split(".", 1)[0]
        if path.name != f"{stem}.jsonl.gz":
            findings.append(
                {
                    "name": path.name,
                    "referenced": True,
                    "status": "blocked",
                    "reason": "unexpected file in the volume directory",
                }
            )
            continue
        if stem in known:
            continue
        try:
            with gzip.open(path, "rb") as handle:
                raw = handle.read()
            meter.count("hidden_scan", path.stat().st_size)
        except (OSError, gzip.BadGzipFile, EOFError) as exc:
            findings.append(
                {
                    "name": stem,
                    "referenced": True,
                    "status": "blocked",
                    "reason": f"unlisted volume cannot be read: {exc}",
                }
            )
            continue
        contains_events = any(
            read_both(line.decode("utf-8")) for line in raw.splitlines() if line.strip()
        ) if raw else False
        findings.append(
            {
                "name": stem,
                "referenced": contains_events,
                "status": "discovered",
                "reason": (
                    "unlisted volume contains archive events; treat it as a replay dependency"
                    if contains_events
                    else "unlisted volume is empty; nothing depends on it"
                ),
            }
        )
    return findings
