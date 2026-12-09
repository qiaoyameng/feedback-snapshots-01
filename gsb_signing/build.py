"""一键构建全部发行工作簿、离线缓存、主册追加件与规模基准。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from .cachestore import release_index_entry, write_manifest, write_release_cache
from .domain import evaluate_case
from .scenarios import (
    REL_R2_MOVE,
    april_append_batch,
    build_case_r1,
    build_case_r2_move,
    build_case_r2_scope,
    build_case_r3_pending,
    build_master,
)
from .workbook import build_case_workbook

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = WORKSPACE_ROOT / "deliverables"


def _build_release(
    directory: Path,
    bundle,
    evaluation,
    release_index: list[dict[str, Any]],
    *,
    central_cache_dir: Path,
) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    workbook_path = directory / bundle.artifact_name
    cache_path = directory / bundle.cache_name
    build_case_workbook(bundle, evaluation, workbook_path, release_index=release_index)
    write_release_cache(cache_path, bundle, evaluation)
    shutil.copyfile(cache_path, central_cache_dir / bundle.cache_name)
    entry = release_index_entry(
        directory.name, bundle, evaluation,
        f"releases/{directory.name}/{bundle.artifact_name}",
        f"releases/{directory.name}/{bundle.cache_name}",
    )
    release_index.append(entry)
    return {
        "release_id": bundle.release_id,
        "case_id": bundle.case_id,
        "workbook": str(workbook_path),
        "cache": str(cache_path),
        "evaluation": evaluation,
        "bundle": bundle,
    }


def build_all(output_root: str | Path | None = None, *, run_bench: bool = True) -> dict[str, Any]:
    output_root = Path(output_root or DEFAULT_OUTPUT)
    releases_root = output_root / "releases"
    central_cache = output_root / "cache"
    master_dir = output_root / "master"
    bench_dir = output_root / "bench"
    reports_dir = output_root / "reports"
    for path in (releases_root, central_cache, master_dir, bench_dir, reports_dir):
        path.mkdir(parents=True, exist_ok=True)

    release_index: list[dict[str, Any]] = []

    r1_bundle = build_case_r1()
    r1_eval = evaluate_case(r1_bundle.case_id, r1_bundle.release_id, r1_bundle.months,
                            r1_bundle.quals, r1_bundle.signs, r1_bundle.conflicts)
    r1_result = _build_release(releases_root / "R1-initial", r1_bundle, r1_eval,
                              release_index, central_cache_dir=central_cache)

    r2_bundle = build_case_r2_move()
    r2_eval = evaluate_case(r2_bundle.case_id, r2_bundle.release_id, r2_bundle.months,
                            r2_bundle.quals, r2_bundle.signs, r2_bundle.conflicts)
    r2_result = _build_release(releases_root / "R2-move", r2_bundle, r2_eval,
                              release_index, central_cache_dir=central_cache)

    r2_scope_bundle = build_case_r2_scope()
    r2_scope_eval = evaluate_case(r2_scope_bundle.case_id, r2_scope_bundle.release_id,
                                  r2_scope_bundle.months, r2_scope_bundle.quals,
                                  r2_scope_bundle.signs, r2_scope_bundle.conflicts)
    r2_scope_result = _build_release(releases_root / "R2-scope", r2_scope_bundle,
                                      r2_scope_eval, release_index,
                                      central_cache_dir=central_cache)

    previous_stats = {"release_id": REL_R2_MOVE, "months": r2_eval.to_cache_dict()["months"]}
    r3_bundle = build_case_r3_pending(previous_stats=previous_stats)
    r3_eval = evaluate_case(r3_bundle.case_id, r3_bundle.release_id, r3_bundle.months,
                            r3_bundle.quals, r3_bundle.signs, r3_bundle.conflicts)
    r3_result = _build_release(releases_root / "R3-pending", r3_bundle, r3_eval,
                              release_index, central_cache_dir=central_cache)

    previous_dir = releases_root / "R3-pending" / "previous"
    previous_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(r2_result["workbook"], previous_dir / "GSB62969_R2_move_snapshot.xlsx")
    shutil.copyfile(r2_result["cache"], previous_dir / r2_bundle.cache_name)

    master_bundle = build_master()
    master_eval = evaluate_case(master_bundle.case_id, master_bundle.release_id,
                                master_bundle.months, master_bundle.quals,
                                master_bundle.signs, master_bundle.conflicts)
    master_workbook = master_dir / master_bundle.artifact_name
    master_cache = master_dir / master_bundle.cache_name
    build_case_workbook(master_bundle, master_eval, master_workbook, release_index=release_index)
    write_release_cache(master_cache, master_bundle, master_eval)
    shutil.copyfile(master_cache, central_cache / master_bundle.cache_name)
    batch_path = master_dir / "append_batch_2026-04.json"
    batch_path.write_text(json.dumps(april_append_batch(), ensure_ascii=False, indent=2), encoding="utf-8")

    master_entry = release_index_entry(
        "master", master_bundle, master_eval,
        f"master/{master_bundle.artifact_name}", f"master/{master_bundle.cache_name}")
    release_index.append(master_entry)

    manifest_path = write_manifest(central_cache / "manifest.json", release_index)

    bench_report: dict[str, Any] | None = None
    if run_bench:
        from .bench import run_benchmark

        bench_report = run_benchmark(bench_dir, rows=100_000)

    summary = {
        "output_root": str(output_root),
        "releases": [
            {"dir": "R1-initial", "workbook": r1_result["workbook"], "cache": r1_result["cache"],
             "status": r1_eval.release_status, "fingerprint": r1_eval.fingerprint,
             "months": [m.__dict__ for m in r1_eval.months]},
            {"dir": "R2-move", "workbook": r2_result["workbook"], "cache": r2_result["cache"],
             "status": r2_eval.release_status, "fingerprint": r2_eval.fingerprint,
             "months": [m.__dict__ for m in r2_eval.months]},
            {"dir": "R2-scope", "workbook": r2_scope_result["workbook"],
             "cache": r2_scope_result["cache"], "status": r2_scope_eval.release_status,
             "fingerprint": r2_scope_eval.fingerprint,
             "months": [m.__dict__ for m in r2_scope_eval.months]},
            {"dir": "R3-pending", "workbook": r3_result["workbook"], "cache": r3_result["cache"],
             "status": r3_eval.release_status, "fingerprint": r3_eval.fingerprint,
             "months": [m.__dict__ for m in r3_eval.months]},
        ],
        "master": {"workbook": str(master_workbook), "cache": str(master_cache),
                   "fingerprint": master_eval.fingerprint,
                   "months": [m.__dict__ for m in master_eval.months]},
        "manifest": str(manifest_path),
        "bench_passed": bool(bench_report and bench_report["passed"]) if bench_report else None,
    }
    (reports_dir / "build_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return summary
