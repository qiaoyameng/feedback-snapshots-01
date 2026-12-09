"""离线缓存（按发行取得的 JSON 汇总）与发行清单。

缓存与工作簿由同一次 :func:`gsb_signing.domain.evaluate_case` 结果写出，
保证“离线缓存和追加后工作簿的实际汇总均可按各自发行取得”且同源。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .domain import Evaluation
from .scenarios import CaseBundle


def write_release_cache(
    cache_path: str | Path,
    bundle: CaseBundle,
    evaluation: Evaluation,
    *,
    extra: dict[str, Any] | None = None,
) -> Path:
    cache_path = Path(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = evaluation.to_cache_dict()
    payload.update(
        {
            "case_title": bundle.title,
            "release_label": bundle.release_label,
            "artifact_workbook": bundle.artifact_name,
            "months_calendar": bundle.months,
            "idempotency": {
                "policy": "更正/重发按 idem_key 幂等；稳定身份+版本号解析当前有效版；复制副本不参与",
                "correction_count": len(bundle.corrections),
            },
        }
    )
    if bundle.previous:
        payload["previous_release"] = bundle.previous
    if extra:
        payload.update(extra)
    cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False), encoding="utf-8")
    return cache_path


def read_cache(cache_path: str | Path) -> dict[str, Any]:
    return json.loads(Path(cache_path).read_text(encoding="utf-8"))


def write_manifest(manifest_path: str | Path, entries: list[dict[str, Any]]) -> Path:
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "task": "GSB1109-PERSONAL-62969",
        "generated_by": "gsb_signing",
        "releases": entries,
        "note": "每个发行目录内含工作簿与 cache_*.json；master 为追加后可继续追加的主册。",
    }
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest_path


def release_index_entry(directory: str, bundle: CaseBundle, evaluation: Evaluation,
                        workbook_rel: str, cache_rel: str) -> dict[str, Any]:
    return {
        "release_id": bundle.release_id,
        "case_id": bundle.case_id,
        "directory": directory,
        "workbook": workbook_rel,
        "cache": cache_rel,
        "status": evaluation.release_status,
        "fingerprint": evaluation.fingerprint,
        "snapshot": {item.month: item.rate_text for item in evaluation.months},
    }
