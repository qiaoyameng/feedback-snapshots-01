"""已保存报告版本的只读重开视图与自证校验。

一个 :class:`ReportVersion` 完全从磁盘上该版本目录中的
``inputs.json`` / ``pivot.json`` / ``detail.jsonl`` / ``manifest.json``
重建，不依赖当前进程里的任何内存状态——因此每一版透视和明细都可以
在新进程中独立重开。

:meth:`ReportVersion.verify` 做三层对证：

1. 清单中记录的文件 SHA-256 与磁盘文件一致（版本未被篡改/损坏）；
2. 用保存的输入重新跑一遍对账引擎，统计指纹与清单一致（旧版能对回
   自己的依据）；
3. 明细片段按班次汇总的确认时长与透视行一致（透视与明细互相说得通）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .model import InputBundle, PendingInterval, Segment
from .reconcile import Reconciler, canonical_stats


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def fingerprint(payload: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


@dataclass
class VerifyResult:
    ok: bool
    file_checks: list[dict[str, Any]]
    recompute_match: bool
    pivot_detail_match: bool
    differences: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "file_checks": self.file_checks,
            "recompute_match": self.recompute_match,
            "pivot_detail_match": self.pivot_detail_match,
            "differences": self.differences,
        }


class ReportVersion:
    """一个不可变报告版本的磁盘重开视图。"""

    def __init__(
        self,
        version_id: str,
        path: Path,
        manifest: dict[str, Any],
        bundle: InputBundle,
        pivot: dict[str, Any],
        details: list[Segment],
    ) -> None:
        self.version_id = version_id
        self.path = path
        self.manifest = manifest
        self.bundle = bundle
        self.pivot_document = pivot
        self.details = details

    @property
    def created_at(self) -> str:
        return self.manifest.get("created_at", "")

    @property
    def parent_version_id(self) -> str | None:
        return self.manifest.get("parent_version_id")

    @property
    def pivot_rows(self) -> list[dict[str, Any]]:
        return list(self.pivot_document.get("shifts", []))

    @property
    def device_pivot_rows(self) -> list[dict[str, Any]]:
        return list(self.pivot_document.get("device_rows", []))

    def pending_conflicts(
        self, shift_id: str | None = None, device_id: str | None = None
    ) -> list[PendingInterval]:
        intervals: list[PendingInterval] = []
        for row in self.pivot_rows:
            if shift_id is not None and row.get("shift_id") != shift_id:
                continue
            for item in row.get("pending_conflicts", []):
                interval = PendingInterval.from_dict(item)
                if device_id is None or interval.device_id == device_id:
                    intervals.append(interval)
        return intervals

    def stop_intervals(
        self, shift_id: str | None = None, device_id: str | None = None
    ) -> list[PendingInterval]:
        intervals: list[PendingInterval] = []
        for row in self.pivot_rows:
            if shift_id is not None and row.get("shift_id") != shift_id:
                continue
            for item in row.get("stop_intervals", []):
                interval = PendingInterval.from_dict(item)
                if device_id is None or interval.device_id == device_id:
                    intervals.append(interval)
        return intervals

    def recompute(self):
        """用该版保存的输入重新计算，返回全新的 ReconciliationResult。"""
        return Reconciler().reconcile(self.bundle)

    def _check_files(self) -> tuple[list[dict[str, Any]], list[str]]:
        checks: list[dict[str, Any]] = []
        differences: list[str] = []
        for name, expected_hash in self.manifest.get("files", {}).items():
            target = self.path / name
            if not target.exists():
                checks.append({"file": name, "ok": False, "reason": "missing"})
                differences.append(f"缺少版本文件 {name}")
                continue
            actual_hash = sha256_file(target)
            ok = actual_hash == expected_hash
            checks.append({"file": name, "ok": ok, "sha256": actual_hash})
            if not ok:
                differences.append(f"文件 {name} 哈希与清单不符")
        return checks, differences

    def _check_pivot_detail(self) -> tuple[bool, list[str]]:
        differences: list[str] = []
        by_shift: dict[str, dict[str, int]] = {}
        status_to_bucket = {
            "confirmed": "confirmed",
            "pending_conflict": "conflict",
            "stopped": "stopped",
            "uncovered": "uncovered",
        }
        for segment in self.details:
            bucket = by_shift.setdefault(
                segment.shift_id,
                {"confirmed": 0, "conflict": 0, "stopped": 0, "uncovered": 0},
            )
            bucket[status_to_bucket[segment.status.value]] += segment.seconds
        for row in self.pivot_rows:
            shift_id = row["shift_id"]
            bucket = by_shift.get(shift_id, {})
            expected = {
                "confirmed": _parse_minutes_to_seconds(row.get("confirmed_minutes")),
                "conflict": _parse_minutes_to_seconds(row.get("conflict_minutes")),
                "stopped": _parse_minutes_to_seconds(row.get("stopped_minutes")),
                "uncovered": _parse_minutes_to_seconds(row.get("uncovered_minutes")),
            }
            for status, seconds in expected.items():
                actual = bucket.get(status, 0)
                if actual != seconds:
                    differences.append(
                        f"班次 {shift_id} {status} 时长不一致: "
                        f"明细 {actual}s vs 透视 {seconds}s"
                    )
        return not differences, differences

    def verify(self) -> VerifyResult:
        file_checks, file_diffs = self._check_files()

        recomputed = self.recompute()
        recompute_match = (
            fingerprint(canonical_stats(recomputed))
            == self.manifest.get("stats_fingerprint")
        )
        recompute_diffs: list[str] = []
        if not recompute_match:
            recompute_diffs.append("按保存输入重算的统计指纹与该版清单不一致")

        pivot_detail_ok, pivot_detail_diffs = self._check_pivot_detail()

        differences = file_diffs + recompute_diffs + pivot_detail_diffs
        ok = (
            all(check["ok"] for check in file_checks)
            and recompute_match
            and pivot_detail_ok
        )
        return VerifyResult(
            ok=ok,
            file_checks=file_checks,
            recompute_match=recompute_match,
            pivot_detail_match=pivot_detail_ok,
            differences=differences,
        )

    def headline(self) -> list[dict[str, Any]]:
        """班次级统计摘要（该版自己的统计值）。"""
        return [
            {
                "version_id": self.version_id,
                "shift_id": row["shift_id"],
                "shift_name": row.get("shift_name", ""),
                "observed_sources": row.get("observed_sources", []),
                "confirmed_average_exact": row.get("confirmed_average_exact"),
                "confirmed_average": row.get("confirmed_average"),
                "provable_hours_exact": row.get("provable_hours_exact"),
                "provable_hours": row.get("provable_hours"),
                "confirmed_minutes": row.get("confirmed_minutes"),
                "conflict_minutes": row.get("conflict_minutes"),
                "conflict_interval_count": row.get("conflict_interval_count"),
                "stopped_minutes": row.get("stopped_minutes"),
                "uncovered_minutes": row.get("uncovered_minutes"),
            }
            for row in self.pivot_rows
        ]


def _parse_minutes_to_seconds(value: Any) -> int:
    if value is None:
        return 0
    from fractions import Fraction

    return int(Fraction(str(value)) * 60)
