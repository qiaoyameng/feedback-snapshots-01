"""版本化报告存储：每一版透视与明细真实落盘、可独立重开。

目录布局::

    <root>/
      index.json                     # 版本索引（只追加）
      versions/
        v0001/
          manifest.json              # 版本元数据、血缘、输入/统计指纹、文件哈希
          inputs.json                # 该版完整输入快照（旧版依据）
          pivot.json                 # 班次透视 + 班次×设备透视（含待核区间证据）
          pivot_shift.csv            # 班次透视表
          pivot_device.csv           # 班次×设备透视表
          detail.jsonl               # 原子片段明细（每行一段，含并列证据）
          detail.csv                 # 明细 CSV
          stats.json                 # 班次级精确统计

保存永远创建新版本目录，绝不改写已有版本；新确认进入新输入束后重新
对账并保存为下一版，旧版仍可由 :meth:`ReportStore.open` 独立重开并
:meth:`ReportVersion.verify` 对回自己的依据。
"""

from __future__ import annotations

import csv
import io
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .model import InputBundle, ReconciliationResult
from .reconcile import canonical_stats
from .report import ReportVersion, fingerprint, sha256_file

SCHEMA_VERSION = "gauge-shift-report/1"
PIVOT_SHIFT_CSV = "pivot_shift.csv"
PIVOT_DEVICE_CSV = "pivot_device.csv"
DETAIL_CSV = "detail.csv"
DETAIL_JSONL = "detail.jsonl"
PIVOT_JSON = "pivot.json"
INPUTS_JSON = "inputs.json"
STATS_JSON = "stats.json"
MANIFEST_JSON = "manifest.json"
INDEX_JSON = "index.json"

_PIVOT_SHIFT_COLUMNS = [
    "version_id",
    "shift_id",
    "shift_name",
    "shift_start",
    "shift_end",
    "shift_span_minutes",
    "device_count",
    "devices",
    "observed_sources",
    "confirmed_minutes",
    "provable_hours",
    "provable_hours_exact",
    "confirmed_average",
    "confirmed_average_exact",
    "confirmed_integral_value_minutes",
    "conflict_minutes",
    "conflict_interval_count",
    "stopped_minutes",
    "uncovered_minutes",
    "segment_count",
    "pending_conflicts",
    "stop_intervals",
    "uncovered_intervals",
]

_PIVOT_DEVICE_COLUMNS = [
    "version_id",
    "shift_id",
    "shift_name",
    "shift_start",
    "shift_end",
    "shift_span_minutes",
    "device_id",
    "observed_sources",
    "confirmed_minutes",
    "provable_hours",
    "provable_hours_exact",
    "confirmed_average",
    "confirmed_average_exact",
    "confirmed_integral_value_minutes",
    "conflict_minutes",
    "conflict_interval_count",
    "stopped_minutes",
    "uncovered_minutes",
    "segment_count",
    "pending_conflicts",
    "stop_intervals",
    "uncovered_intervals",
]

_DETAIL_COLUMNS = [
    "segment_id",
    "shift_id",
    "device_id",
    "start",
    "end",
    "seconds",
    "minutes_exact",
    "status",
    "status_zh",
    "value",
    "source_ids",
    "resolved_by",
    "parent_reading_ids",
    "evidence_json",
]


@dataclass(frozen=True)
class SavedVersion:
    version_id: str
    path: Path
    manifest: dict[str, Any]


class ReportStore:
    """文件系统上的不可变版本库。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.versions_dir = self.root / "versions"

    def initialize(self) -> None:
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        if not (self.root / INDEX_JSON).exists():
            self._write_json(self.root / INDEX_JSON, {"schema": SCHEMA_VERSION, "versions": []})

    # -- 保存 -------------------------------------------------------------

    def save(
        self,
        bundle: InputBundle,
        result: ReconciliationResult,
        *,
        parent_version_id: str | None = None,
        created_at: datetime | None = None,
    ) -> SavedVersion:
        self.initialize()
        index = self._read_index()
        if parent_version_id is None and index["versions"]:
            parent_version_id = index["versions"][-1]["version_id"]
        version_id = self._next_version_id(index)
        version_dir = self.versions_dir / version_id
        if version_dir.exists():
            raise FileExistsError(f"版本目录已存在: {version_dir}")
        version_dir.mkdir(parents=True)

        created = (created_at or datetime.now(timezone.utc)).isoformat()
        input_payload = bundle.to_dict()
        stats_payload = canonical_stats(result)
        pivot_document = {
            "schema": SCHEMA_VERSION,
            "version_id": version_id,
            "created_at": created,
            "shifts": result.pivot_rows(version_id),
            "device_rows": result.device_pivot_rows(version_id),
        }
        segments = result.all_segments()

        self._write_json(version_dir / INPUTS_JSON, input_payload)
        self._write_json(version_dir / STATS_JSON, stats_payload)
        self._write_json(version_dir / PIVOT_JSON, pivot_document)
        self._write_text(
            version_dir / PIVOT_SHIFT_CSV,
            self._csv_text(_PIVOT_SHIFT_COLUMNS, pivot_document["shifts"]),
        )
        self._write_text(
            version_dir / PIVOT_DEVICE_CSV,
            self._csv_text(_PIVOT_DEVICE_COLUMNS, pivot_document["device_rows"]),
        )
        self._write_jsonl(version_dir / DETAIL_JSONL, [segment.to_dict() for segment in segments])
        self._write_text(
            version_dir / DETAIL_CSV,
            self._detail_csv_text(segments),
        )

        files = {}
        for name in (
            INPUTS_JSON,
            STATS_JSON,
            PIVOT_JSON,
            PIVOT_SHIFT_CSV,
            PIVOT_DEVICE_CSV,
            DETAIL_JSONL,
            DETAIL_CSV,
        ):
            files[name] = sha256_file(version_dir / name)

        manifest = {
            "schema": SCHEMA_VERSION,
            "version_id": version_id,
            "created_at": created,
            "parent_version_id": parent_version_id,
            "bundle_id": bundle.bundle_id,
            "input_fingerprint": fingerprint(input_payload),
            "stats_fingerprint": fingerprint(stats_payload),
            "files": files,
            "shifts": [
                {
                    "shift_id": row["shift_id"],
                    "shift_name": row.get("shift_name", ""),
                    "observed_sources": row["observed_sources"],
                    "confirmed_average_exact": row["confirmed_average_exact"],
                    "provable_hours_exact": row["provable_hours_exact"],
                    "confirmed_minutes": row["confirmed_minutes"],
                    "conflict_minutes": row["conflict_minutes"],
                    "conflict_interval_count": row["conflict_interval_count"],
                    "stopped_minutes": row["stopped_minutes"],
                    "uncovered_minutes": row["uncovered_minutes"],
                    "segment_count": row["segment_count"],
                }
                for row in pivot_document["shifts"]
            ],
        }
        self._write_json(version_dir / MANIFEST_JSON, manifest)

        index_entry = {
            "version_id": version_id,
            "created_at": created,
            "parent_version_id": parent_version_id,
            "bundle_id": bundle.bundle_id,
            "input_fingerprint": manifest["input_fingerprint"],
            "stats_fingerprint": manifest["stats_fingerprint"],
            "shifts": manifest["shifts"],
        }
        index["versions"].append(index_entry)
        self._atomic_write_json(self.root / INDEX_JSON, index)
        return SavedVersion(version_id=version_id, path=version_dir, manifest=manifest)

    # -- 重开 -------------------------------------------------------------

    def list_versions(self) -> list[dict[str, Any]]:
        self.initialize()
        index = self._read_index()
        if index["versions"]:
            return list(index["versions"])
        entries = []
        for manifest_path in sorted(self.versions_dir.glob("v*/manifest.json")):
            entries.append(json.loads(manifest_path.read_text(encoding="utf-8")))
        return entries

    def open(self, version_id: str) -> ReportVersion:
        version_dir = self.versions_dir / version_id
        manifest_path = version_dir / MANIFEST_JSON
        if not manifest_path.exists():
            available = [entry["version_id"] for entry in self.list_versions()]
            raise KeyError(f"未知版本 {version_id!r}；可用版本: {available}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        bundle = InputBundle.from_dict(
            json.loads((version_dir / INPUTS_JSON).read_text(encoding="utf-8"))
        )
        pivot = json.loads((version_dir / PIVOT_JSON).read_text(encoding="utf-8"))
        details = []
        with (version_dir / DETAIL_JSONL).open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    from .model import Segment

                    details.append(Segment.from_dict(json.loads(line)))
        return ReportVersion(
            version_id=version_id,
            path=version_dir,
            manifest=manifest,
            bundle=bundle,
            pivot=pivot,
            details=details,
        )

    def open_latest(self) -> ReportVersion:
        versions = self.list_versions()
        if not versions:
            raise FileNotFoundError(f"存储 {self.root} 中还没有任何版本")
        return self.open(versions[-1]["version_id"])

    # -- 内部工具 ----------------------------------------------------------

    def _read_index(self) -> dict[str, Any]:
        index_path = self.root / INDEX_JSON
        if not index_path.exists():
            return {"schema": SCHEMA_VERSION, "versions": []}
        return json.loads(index_path.read_text(encoding="utf-8"))

    def _next_version_id(self, index: dict[str, Any]) -> str:
        max_number = 0
        for entry in index["versions"]:
            version_id = entry["version_id"]
            if version_id.startswith("v") and version_id[1:].isdigit():
                max_number = max(max_number, int(version_id[1:]))
        for directory in self.versions_dir.glob("v*"):
            suffix = directory.name[1:]
            if suffix.isdigit():
                max_number = max(max_number, int(suffix))
        return f"v{max_number + 1:04d}"

    @staticmethod
    def _write_text(path: Path, text: str) -> None:
        path.write_text(text, encoding="utf-8")

    @staticmethod
    def _write_json(path: Path, payload: Any) -> None:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )

    @staticmethod
    def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
        lines = [json.dumps(row, ensure_ascii=False) for row in rows]
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    @staticmethod
    def _atomic_write_json(path: Path, payload: Any) -> None:
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, path)

    @staticmethod
    def _flatten(value: Any) -> Any:
        if isinstance(value, (list, dict)):
            return json.dumps(value, ensure_ascii=False)
        if value is None:
            return ""
        return value

    def _csv_text(
        self, columns: list[str], rows: list[dict[str, Any]]
    ) -> str:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({column: self._flatten(row.get(column, "")) for column in columns})
        return buffer.getvalue()

    def _detail_csv_text(self, segments: list[Any]) -> str:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=_DETAIL_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for segment in segments:
            payload = segment.to_dict()
            writer.writerow(
                {
                    "segment_id": payload["segment_id"],
                    "shift_id": payload["shift_id"],
                    "device_id": payload["device_id"],
                    "start": payload["start"],
                    "end": payload["end"],
                    "seconds": payload["seconds"],
                    "minutes_exact": payload["minutes_exact"],
                    "status": payload["status"],
                    "status_zh": payload["status_zh"],
                    "value": payload["value"] if payload["value"] is not None else "",
                    "source_ids": ";".join(payload["source_ids"]),
                    "resolved_by": payload["resolved_by"] or "",
                    "parent_reading_ids": ";".join(payload["parent_reading_ids"]),
                    "evidence_json": json.dumps(payload["evidence"], ensure_ascii=False),
                }
            )
        return buffer.getvalue()


def save_version(
    store_root: str | Path,
    bundle: InputBundle,
    result: ReconciliationResult | None = None,
    *,
    parent_version_id: str | None = None,
) -> SavedVersion:
    """便捷函数：对账并保存一个新版本。"""
    if result is None:
        from .reconcile import reconcile

        result = reconcile(bundle)
    return ReportStore(store_root).save(
        bundle, result, parent_version_id=parent_version_id
    )


def open_version(store_root: str | Path, version_id: str) -> ReportVersion:
    """便捷函数：从指定存储独立重开某一版。"""
    return ReportStore(store_root).open(version_id)
