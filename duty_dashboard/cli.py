"""End-to-end build + acceptance entry point for the duty dashboard."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import scenario
from .builder import build_workbook
from .incremental import write_rebuild_manifest
from .verify import run_acceptance

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "output"

BOOK_SPECS = [
    {
        "filename": "duty_dashboard_v1_before_correction.xlsx",
        "issuance": scenario.ISSUANCE_V1,
        "profile_factory": scenario.standard_profile,
        "label": "V1 旧版（上午首次签发）",
    },
    {
        "filename": "duty_dashboard_v2_after_correction.xlsx",
        "issuance": scenario.ISSUANCE_V2,
        "profile_factory": scenario.standard_profile,
        "label": "V2 新版（收班更正签发）",
    },
    {
        "filename": "duty_dashboard_robust_keyed.xlsx",
        "issuance": scenario.ISSUANCE_V3,
        "profile_factory": scenario.robust_profile,
        "label": "V3 演进版（对照日期+同名站+换批次）",
    },
    {
        "filename": "duty_dashboard_robust_alt_layout.xlsx",
        "issuance": scenario.ISSUANCE_V3,
        "profile_factory": scenario.alt_layout_profile,
        "label": "V3 换布局版（列序/站序改变）",
    },
]


def build_all(output_dir: str | Path = DEFAULT_OUTPUT) -> tuple[list[Any], str, dict]:
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    db_path = out_dir / "duty_dashboard.sqlite"
    store = scenario.seed_store(db_path)

    build_manifest: dict[str, Any] = {"books": []}
    results = []
    for spec in BOOK_SPECS:
        profile = spec["profile_factory"]()
        result = build_workbook(
            store, spec["issuance"], out_dir / spec["filename"], profile)
        results.append(result)
        link_map_name = (
            f"link_map_{spec['issuance']}_{profile.layout_id}.json")
        link_map_path = out_dir / link_map_name
        link_map_path.write_text(
            json.dumps({
                "file": spec["filename"],
                "issuance_id": result.issuance_id,
                "layout_id": result.layout_id,
                "meta": result.meta,
                "geometry": _jsonable(result.geometry),
                "anchors": result.anchors,
                "ticket_anchors": result.ticket_anchors,
                "links": result.links,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8")
        build_manifest["books"].append({
            "file": spec["filename"],
            "label": spec["label"],
            "issuance_id": result.issuance_id,
            "layout_id": result.layout_id,
            "meta": result.meta,
            "link_count": len(result.links),
            "evidence_block_count": len(result.anchors),
            "link_map": link_map_path.name,
        })

    # Incremental single-station late correction demo on a copy.
    store.close()
    demo_db = out_dir / "incremental_demo.sqlite"
    demo_store = scenario.build_incremental_demo_store(db_path, demo_db)
    audit = demo_store.trace_summary()
    a_station = scenario.ST_A
    a_region = demo_store.station(a_station)["region_id"]
    write_rebuild_manifest(
        out_dir / "rebuild_manifest.json", demo_store,
        target_station_id=a_station,
        report_id=scenario.REPORT_A,
        old_ticket_id=scenario.TKT_A_WED_002,
        new_ticket_id="TKT-A-WED-003-LATE",
        old_quantity=8.0,
        new_quantity=10.0,
        old_date=scenario.WED,
        new_date=scenario.WED,
        region_id=a_region,
        sql_audit=audit,
    )
    demo_store.close()

    (out_dir / "build_manifest.json").write_text(
        json.dumps(build_manifest, ensure_ascii=False, indent=2),
        encoding="utf-8")

    checks, report = run_acceptance(out_dir)
    return checks, report, build_manifest


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    output_dir = DEFAULT_OUTPUT
    if "--output" in argv:
        output_dir = Path(argv[argv.index("--output") + 1])
    checks, report, _manifest = build_all(output_dir)
    print(report)
    failed = [c for c in checks if not c.ok]
    print(f"Artifacts in: {Path(output_dir).resolve()}")
    if failed:
        print(f"ACCEPTANCE FAILED: {len(failed)} check(s)")
        return 1
    print("ACCEPTANCE PASSED: every requirement check succeeded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
