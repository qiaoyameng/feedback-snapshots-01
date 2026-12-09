"""Shared helpers for the offline waiting-time compliance report."""

from __future__ import annotations

import hashlib
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


def dumps_canonical(obj: Any, indent: int | None = 2) -> str:
    """Serialize JSON deterministically (sorted keys, stable unicode)."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=indent) + "\n"


def dumps_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_fingerprint(payload: Any) -> str:
    return sha256_bytes(dumps_compact(payload).encode("utf-8"))


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def identity_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return iso_utc(datetime.fromtimestamp(epoch, tz=timezone.utc))


def median(values: Sequence[float]) -> float:
    return statistics.median(values) if values else 0.0


def format_boundary(le_value: float, unit_display: str) -> str:
    """Render a bucket boundary the way the report speaks about it (e.g. 200 ms)."""
    return f"{le_value:g} {unit_display}".strip()


def as_int_count(value: float) -> int:
    return int(round(value))
