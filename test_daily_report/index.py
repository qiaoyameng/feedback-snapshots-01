"""按 job ID 归档的制品索引。

索引是 job 归属的唯一权威来源：每条记录明确给出
``job_id`` / ``platform`` / ``logical_run`` / ``replaces``。
加载器兼容多种常见 JSON 形态与字段命名。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Optional

from .model import ArtifactIndexEntry, normalize_platform

_JOB_ID_KEYS = ("job_id", "jobId", "job", "id", "build_id")
_PLATFORM_KEYS = ("platform", "os", "runner_platform", "platform_name")
_RUN_KEYS = ("logical_run", "logicalRun", "run", "logical_name", "suite_run")
_REPLACES_KEYS = (
    "replaces",
    "replaces_job",
    "replaced_job",
    "supersedes",
    "supersedes",
)
_EXPECTED_PARTS_KEYS = (
    "expected_parts",
    "expectedParts",
    "expected_reports",
    "parts_expected",
)
_VERSION_KEYS = ("version", "artifact_version", "revision")
_NOTE_KEYS = ("note", "description", "remark")


def _first_key(mapping: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _as_job_id(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return None


def parse_index_entry(
    raw: Any, *, fallback_job_id: Optional[int] = None
) -> ArtifactIndexEntry:
    """把一条索引原始记录解析为 :class:`ArtifactIndexEntry`。"""
    if isinstance(raw, ArtifactIndexEntry):
        return raw
    if not isinstance(raw, dict):
        raise ValueError(f"制品索引条目必须是对象，实际为 {type(raw).__name__}")

    job_id = _as_job_id(_first_key(raw, _JOB_ID_KEYS))
    if job_id is None:
        job_id = _as_job_id(fallback_job_id)
    if job_id is None:
        raise ValueError(f"制品索引条目缺少 job ID: {raw!r}")

    platform_raw = _first_key(raw, _PLATFORM_KEYS)
    if platform_raw is None:
        raise ValueError(f"索引 job {job_id} 缺少 platform 字段: {raw!r}")
    platform = normalize_platform(platform_raw)

    logical_run = _first_key(raw, _RUN_KEYS)
    if logical_run is None:
        # 允许把逻辑运行直接放在 platform 同级的 name/key 里，缺省用平台名。
        logical_run = str(raw.get("logical") or raw.get("name") or platform).strip()
    logical_run = str(logical_run).strip()

    replaces_raw = _first_key(raw, _REPLACES_KEYS)
    replaces = _as_job_id(replaces_raw)
    if replaces is not None and replaces == job_id:
        replaces = None

    expected_parts_raw = _first_key(raw, _EXPECTED_PARTS_KEYS) or []
    if isinstance(expected_parts_raw, str):
        expected_parts = [
            part.strip() for part in expected_parts_raw.split(",") if part.strip()
        ]
    elif isinstance(expected_parts_raw, list):
        expected_parts = [
            str(part).strip() for part in expected_parts_raw if str(part).strip()
        ]
    else:
        expected_parts = []

    version = _first_key(raw, _VERSION_KEYS)
    note = _first_key(raw, _NOTE_KEYS)

    return ArtifactIndexEntry(
        job_id=job_id,
        platform=platform,
        logical_run=logical_run,
        replaces=replaces,
        expected_parts=expected_parts,
        version=str(version) if version is not None else None,
        note=str(note) if note is not None else None,
    )


class ArtifactIndex:
    """job ID → 索引条目的内存索引，支持增量登记与替代链查询。"""

    def __init__(self, entries: Optional[Iterable[ArtifactIndexEntry]] = None) -> None:
        self._entries: dict[int, ArtifactIndexEntry] = {}
        if entries:
            for entry in entries:
                self.add(entry)

    def add(self, entry: ArtifactIndexEntry) -> None:
        self._entries[entry.job_id] = entry

    def upsert_raw(
        self, raw: Any, *, fallback_job_id: Optional[int] = None
    ) -> ArtifactIndexEntry:
        entry = parse_index_entry(raw, fallback_job_id=fallback_job_id)
        self.add(entry)
        return entry

    def get(self, job_id: Any) -> Optional[ArtifactIndexEntry]:
        normalized = _as_job_id(job_id)
        if normalized is None:
            return None
        return self._entries.get(normalized)

    def require(self, job_id: Any) -> ArtifactIndexEntry:
        entry = self.get(job_id)
        if entry is None:
            raise KeyError(f"制品索引中没有 job {job_id} 的归档记录")
        return entry

    def all(self) -> list[ArtifactIndexEntry]:
        return [self._entries[job_id] for job_id in sorted(self._entries)]

    def __contains__(self, job_id: object) -> bool:
        normalized = _as_job_id(job_id)
        return normalized is not None and normalized in self._entries

    def __len__(self) -> int:
        return len(self._entries)

    def runs(self) -> dict[tuple[str, str], list[ArtifactIndexEntry]]:
        """按 ``(platform, logical_run)`` 分组，组内按 job ID 排序。"""
        groups: dict[tuple[str, str], list[ArtifactIndexEntry]] = {}
        for entry in self.all():
            groups.setdefault((entry.platform, entry.logical_run), []).append(entry)
        for group in groups.values():
            group.sort(key=lambda item: item.job_id)
        return groups

    def chain(self, group: list[ArtifactIndexEntry]) -> list[ArtifactIndexEntry]:
        """把一组条目整理成从原始执行到当前头部的替代链（根 → 头）。

        无法连成单链时，按替代关系尽力排序；环或断链由对账层告警。
        """
        by_id = {entry.job_id: entry for entry in group}
        targets = {entry.replaces for entry in group if entry.replaces is not None}
        heads = [entry for entry in group if entry.job_id not in targets]
        if not heads:
            return sorted(group, key=lambda item: item.job_id)

        # 每个组通常只有一个头；多个头时各自展开后按 job id 排序拼接。
        ordered: list[ArtifactIndexEntry] = []
        seen: set[int] = set()
        for head in sorted(heads, key=lambda item: item.job_id):
            chain: list[ArtifactIndexEntry] = []
            current: Optional[ArtifactIndexEntry] = head
            while current is not None and current.job_id not in seen:
                chain.append(current)
                seen.add(current.job_id)
                predecessor_id = current.replaces
                if predecessor_id is None:
                    break
                current = by_id.get(predecessor_id)
            ordered.extend(reversed(chain))
        remaining = [
            entry
            for entry in sorted(group, key=lambda item: item.job_id)
            if entry.job_id not in seen
        ]
        ordered.extend(remaining)
        return ordered

    def to_dict(self) -> dict[str, Any]:
        return {"entries": [entry.to_dict() for entry in self.all()]}


def _extract_records(data: Any) -> list[tuple[Any, Optional[int]]]:
    """把索引文件内容归一为 ``(原始条目, 兜底 job id)`` 列表。"""
    if isinstance(data, ArtifactIndex):
        return [(entry, None) for entry in data.all()]
    if isinstance(data, list):
        return [(item, None) for item in data]
    if isinstance(data, dict):
        for container_key in ("entries", "index", "artifacts", "jobs", "items"):
            container = data.get(container_key)
            if isinstance(container, list):
                return [(item, None) for item in container]
            if isinstance(container, dict):
                return [(raw, _as_job_id(key)) for key, raw in container.items()]
        # 字典本身就是 job_id → 条目 的映射。
        return [(raw, _as_job_id(key)) for key, raw in data.items()]
    raise ValueError(f"无法识别的制品索引结构: {type(data).__name__}")


def load_index(source: Any) -> ArtifactIndex:
    """从路径、JSON 字符串或已解析对象加载 :class:`ArtifactIndex`。"""
    if isinstance(source, ArtifactIndex):
        return source
    if isinstance(source, (str, Path)):
        path = Path(source)
        if path.exists() and path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
        else:
            data = json.loads(str(source))
    else:
        data = source

    index = ArtifactIndex()
    for raw, fallback_job_id in _extract_records(data):
        index.upsert_raw(raw, fallback_job_id=fallback_job_id)
    return index
