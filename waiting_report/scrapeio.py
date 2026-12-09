"""Load frozen offline scrape bundles.

A bundle is a directory containing ``bundle.json`` (capture index with SHA-256
hashes) plus the raw Prometheus text exposition bodies that a client emitted at
each scrape. Every metric value used by the report is re-parsed from those text
files with ``prometheus_client.parser``; the manifest only supplies capture
metadata (time, station/period tagging, role).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from prometheus_client.parser import text_string_to_metric_families

from .util import as_int_count, parse_iso, sha256_file

BUNDLES_DIR = Path("offline_scrapes") / "bundles"


class ScrapeArchiveError(RuntimeError):
    pass


@dataclass
class BucketPoint:
    le_label: str
    le_value: float
    cumulative: float


@dataclass
class Snapshot:
    station_id: str
    period_id: str
    bundle_id: str
    source_ref: str
    source_path: Path
    captured_at: Any
    role: str
    metric_name: str
    buckets: list[BucketPoint] = field(default_factory=list)
    count: int = 0
    sum_value: float = 0.0
    identity_epoch: float | None = None
    identity_value: str | None = None
    sha256: str = ""
    applies_to_period: str | None = None
    applies_to_segment: str | None = None
    arrived_at: str | None = None
    manifest_entry: dict[str, Any] = field(default_factory=dict)


@dataclass
class Bundle:
    bundle_id: str
    dir: Path
    manifest: dict[str, Any]
    snapshots: list[Snapshot]


def bundles_root(root: Path) -> Path:
    return root / BUNDLES_DIR


def load_bundle(root: Path, bundle_id: str) -> Bundle:
    bundle_dir = bundles_root(root) / bundle_id
    manifest_path = bundle_dir / "bundle.json"
    if not manifest_path.is_file():
        raise ScrapeArchiveError(f"缺少档案清单: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("bundle_id") != bundle_id:
        raise ScrapeArchiveError(
            f"清单 bundle_id={manifest.get('bundle_id')!r} 与目录 {bundle_id!r} 不一致"
        )

    snapshots: list[Snapshot] = []
    for entry in manifest.get("files", []):
        rel_path = entry["path"]
        file_path = bundle_dir / rel_path
        if not file_path.is_file():
            raise ScrapeArchiveError(f"档案文件缺失: {file_path}")
        text = file_path.read_text(encoding="utf-8")
        snapshots.append(parse_snapshot(text, entry, bundle_id, file_path, root))
    return Bundle(bundle_id=bundle_id, dir=bundle_dir, manifest=manifest, snapshots=snapshots)


def load_bundles(root: Path, bundle_ids: list[str]) -> list[Bundle]:
    return [load_bundle(root, bundle_id) for bundle_id in bundle_ids]


def parse_snapshot(
    text: str,
    entry: dict[str, Any],
    bundle_id: str,
    file_path: Path,
    root: Path,
) -> Snapshot:
    metric_name = entry.get("metric")
    if not metric_name:
        raise ScrapeArchiveError(f"{file_path}: 清单缺少 metric 字段")

    families = list(text_string_to_metric_families(text))
    histogram_family = None
    identity_epoch: float | None = None
    identity_value: str | None = None

    for family in families:
        if family.name == "process_start_time_seconds" and family.type == "gauge":
            if family.samples:
                identity_epoch = float(family.samples[0].value)
                identity_value = entry.get("identity") or str(identity_epoch)
        if family.name == metric_name and family.type == "histogram":
            histogram_family = family

    if histogram_family is None:
        raise ScrapeArchiveError(
            f"{file_path}: 文本中找不到 histogram 族 {metric_name!r}（实际族: "
            f"{[f.name for f in families]}）"
        )

    buckets: list[BucketPoint] = []
    count_value: int | None = None
    sum_value = 0.0
    label_station: str | None = None

    for sample in histogram_family.samples:
        if sample.name == f"{metric_name}_bucket":
            le_label = sample.labels.get("le")
            if le_label is None:
                continue
            if label_station is None:
                label_station = sample.labels.get("station")
            if le_label == "+Inf":
                continue
            buckets.append(
                BucketPoint(
                    le_label=le_label,
                    le_value=float(le_label),
                    cumulative=float(sample.value),
                )
            )
        elif sample.name == f"{metric_name}_count":
            count_value = as_int_count(float(sample.value))
            if label_station is None:
                label_station = sample.labels.get("station")
        elif sample.name == f"{metric_name}_sum":
            sum_value = float(sample.value)

    if count_value is None:
        raise ScrapeArchiveError(f"{file_path}: 缺少 {metric_name}_count 样本")

    buckets.sort(key=lambda point: point.le_value)
    station_id = entry.get("station") or label_station
    if not station_id:
        raise ScrapeArchiveError(f"{file_path}: 无法确定 station 标签")
    if label_station is not None and label_station != station_id:
        raise ScrapeArchiveError(
            f"{file_path}: 清单 station={station_id!r} 与文本标签 station={label_station!r} 不一致"
        )

    captured_at = parse_iso(entry["captured_at"])
    source_ref = f"offline_scrapes/bundles/{bundle_id}/{entry['path']}"
    return Snapshot(
        station_id=station_id,
        period_id=entry["period"],
        bundle_id=bundle_id,
        source_ref=source_ref,
        source_path=file_path,
        captured_at=captured_at,
        role=entry.get("role", "scrape"),
        metric_name=metric_name,
        buckets=buckets,
        count=count_value,
        sum_value=sum_value,
        identity_epoch=identity_epoch,
        identity_value=identity_value,
        sha256=sha256_file(file_path),
        applies_to_period=entry.get("applies_to_period"),
        applies_to_segment=entry.get("applies_to_segment"),
        arrived_at=entry.get("arrived_at"),
        manifest_entry=entry,
    )


def bundle_index_dict(bundle: Bundle) -> dict[str, Any]:
    return {
        "bundle_id": bundle.bundle_id,
        "title": bundle.manifest.get("title"),
        "description": bundle.manifest.get("description"),
        "created_at": bundle.manifest.get("created_at"),
        "format": bundle.manifest.get("format"),
        "files": [
            {
                "path": entry["path"],
                "station": entry.get("station"),
                "period": entry.get("period"),
                "captured_at": entry.get("captured_at"),
                "role": entry.get("role", "scrape"),
                "sha256": entry.get("sha256"),
            }
            for entry in bundle.manifest.get("files", [])
        ],
    }
