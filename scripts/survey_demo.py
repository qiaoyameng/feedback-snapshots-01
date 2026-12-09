#!/usr/bin/env python3
"""Build the canonical regional-survey scenario and verify every contract rule.

Usage:
    .venv/bin/python scripts/survey_demo.py verify
        Build the scenario in memory and run acceptance assertions.
        Exits non-zero if any rule fails.

    .venv/bin/python scripts/survey_demo.py init [PATH]
        Write the scenario (three frozen releases v1/v2/v3) to a SQLite file,
        by default demos/survey/survey.db, and print the serve command.

    .venv/bin/python scripts/survey_demo.py report [PATH]
        Print the region reports for every release in the built scenario.

The same scenario and expected numbers are exercised by
tests/test_survey_report.py and by the Datasette HTTP tests.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from datasette.survey import (  # noqa: E402
    PERIOD_ID,
    SurveyService,
    build_demo_service,
    weighted_nearest_rank,
)

DEFAULT_DB_PATH = REPO_ROOT / "demos" / "survey" / "survey.db"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    marker = "PASS" if condition else "FAIL"
    print(f"[{marker}] {name}" + (f" -- {detail}" if detail and not condition else ""))


def approx(actual: float | None, expected: float, tolerance: float = 1e-9) -> bool:
    return actual is not None and abs(float(actual) - expected) <= tolerance


def run_contract_checks(service: SurveyService) -> None:
    v1 = service.get_release("v1")
    v2 = service.get_release("v2")
    v3 = service.get_release("v3")
    n1 = v1["regions"]["north"]
    s1 = v1["regions"]["south"]
    e1 = v1["regions"]["east"]
    w1 = v1["regions"]["west"]
    s2 = v2["regions"]["south"]
    e2 = v2["regions"]["east"]
    w2 = v2["regions"]["west"]
    e3 = v3["regions"]["east"]
    w3 = v3["regions"]["west"]
    n3 = v3["regions"]["north"]
    s3 = v3["regions"]["south"]

    # --- Coverage keeps the whole frame, including non-respondents.
    check("v1 north denominator is the full frame (6, incl. missing p_n6)", n1["frame_count"] == 6, str(n1["frame_count"]))
    check("v1 north confirmed headcount is 5 (zero-value and zero-weight sheets included)", n1["confirmed_count"] == 5, str(n1["confirmed_count"]))
    check("v1 north headcount coverage = 5/6", approx(n1["headcount_coverage"], 5 / 6), str(n1["headcount_coverage"]))
    check("v1 north weight coverage = 14/20 = 0.7", approx(n1["weight_coverage"], 0.7), str(n1["weight_coverage"]))
    check("v1 north missing report counted in denominator (1 person, weight 6)", n1["missing_count"] == 1 and n1["missing_weight"] == 6)

    # --- Exact zeros are valid and handled differently.
    page_n1 = service.observations_page("v1", "north", page=1, page_size=10)
    persons = {row["person_id"]: row for row in page_n1["rows"]}
    check("p_n2 true value 0 is confirmed with weight 3", persons["p_n2"]["status"] == "confirmed" and persons["p_n2"]["value"] == 0)
    check("p_n3 weight 0 is confirmed and still a received sheet", persons["p_n3"]["status"] == "confirmed" and persons["p_n3"]["weight"] == 0 and persons["p_n3"]["value"] == 80)
    check("zero-value observation sits at rank front and moves P50 to 40", n1["p50"] == 40 and n1["p95"] == 70, f"p50={n1['p50']} p95={n1['p95']}")
    check(
        "weighted nearest-rank unit: zero-value block crosses first target",
        weighted_nearest_rank([(0, 3), (10, 2), (40, 4), (70, 5), (80, 0)], 0.5) == 40,
    )
    check(
        "weighted nearest-rank unit: zero-weight tail never crosses",
        weighted_nearest_rank([(10, 2), (40, 4), (70, 5), (80, 0)], 0.95) == 70,
    )

    # --- Two archives supply frame+weights; duplicates collapse; bad value rejected.
    arc1_frame = service.store.load_frame(PERIOD_ID)
    check("both archives loaded frame rows (14 unique persons x batches)", len(arc1_frame) == 28, str(len(arc1_frame)))
    v1_person_rows = service.store.all_release_persons("v1")
    check("each person appears exactly once in a release snapshot", len({row["person_id"] for row in v1_person_rows}) == len(v1_person_rows) == 14)
    p_n1_v1 = [row for row in v1_person_rows if row["person_id"] == "p_n1"]
    check("compatible duplicate ballot p_n1 adopted once at value 10", len(p_n1_v1) == 1 and p_n1_v1[0]["value"] == 10)
    check("out-of-range value 120 rejected while legal 40 stands", n1["rejected_ballot_count"] == 1 and persons["p_n4"]["value"] == 40)

    # --- Missing-weight interval bounds.
    check("v1 north P50 interval [10, 70]", n1["quantile_interval"]["p50"] == [10, 70], str(n1["quantile_interval"]["p50"]))
    check("v1 north P95 interval [70, 100]", n1["quantile_interval"]["p95"] == [70, 100], str(n1["quantile_interval"]["p95"]))
    check("v1 east P50 interval reaches legal minimum 0 via missing mass", e1["quantile_interval"]["p50"] == [0, 90], str(e1["quantile_interval"]["p50"]))
    check("clean region without missing has point interval", s1["quantile_interval"]["p50"] == [25, 25] and s1["p50"] == 25 and s1["p95"] == 60)
    check("v1 west P50=20 P95=80", w1["p50"] == 20 and w1["p95"] == 80)

    # --- Move correction: old denominator retires, new region counts once.
    check("v2 south denominator retires p_move (frame 2 / weight 2)", s2["frame_count"] == 2 and s2["frame_weight"] == 2, f"{s2['frame_count']}/{s2['frame_weight']}")
    check("v2 south quantile recomputed over remaining persons P50=50 P95=60", s2["p50"] == 50 and s2["p95"] == 60)
    check("v2 east gains p_move once (frame 4 / weight 13, confirmed 3 / 9)", e2["frame_count"] == 4 and e2["frame_weight"] == 13 and e2["confirmed_count"] == 3 and e2["covered_weight"] == 9)
    move_rows = [row for row in service.store.all_release_persons("v2") if row["person_id"] == "p_move"]
    check("p_move has exactly one v2 snapshot row attributed to east value 35", len(move_rows) == 1 and move_rows[0]["region_id"] == "east" and move_rows[0]["value"] == 35)
    check("v2 records the move explanation south -> east", bool(v2["moves"]) and v2["moves"][0]["from_region_id"] == "south" and v2["moves"][0]["to_region_id"] == "east")
    old_south = service.store.all_release_persons("v1", "south")
    old_move = [row for row in old_south if row["person_id"] == "p_move"]
    check("old v1 south report still audits p_move at south value 25", len(old_move) == 1 and old_move[0]["region_id"] == "south" and old_move[0]["value"] == 25 and s1["p50"] == 25 and s1["p95"] == 60)
    check("old v2 west report unaffected by later v3 conflict (P50=20 P95=80)", w2["quantile_status"] == "ok" and w2["p50"] == 20 and w2["p95"] == 80)

    # --- Conflict: no definite quantile at either end, explanations cite true ballots.
    check("v3 east withholds definite quantile under conflict", e3["quantile_status"] == "conflict" and e3["p50"] is None and e3["p95"] is None)
    check("v3 west withholds definite quantile under conflict", w3["quantile_status"] == "conflict" and w3["p50"] is None and w3["p95"] is None)
    check("v3 has one conflict group p_dual spanning east+west", len(v3["conflicts"]) == 1 and v3["conflicts"][0]["person_id"] == "p_dual" and v3["conflicts"][0]["regions"] == ["east", "west"])
    east_expl = e3["conflicts"][0]["explanation_zh"] if e3["conflicts"] else ""
    west_expl = w3["conflicts"][0]["explanation_zh"] if w3["conflicts"] else ""
    check("east explanation cites both true ballots b-dual-east(44) and b-dual-west(55)", "b-dual-east" in east_expl and "44" in east_expl and "b-dual-west" in east_expl and "55" in east_expl)
    check("west explanation is the same true-ballot-consistent account", "b-dual-east" in west_expl and "b-dual-west" in west_expl and "east" in west_expl and "west" in west_expl)
    check("v3 clean regions still publish definite quantiles", n3["quantile_status"] == "ok" and n3["p50"] == 40 and n3["p95"] == 70 and s3["p50"] == 50 and s3["p95"] == 60)
    check("v3 east/west coverage still published from frozen adoption set", approx(e3["headcount_coverage"], 3 / 4) and approx(w3["headcount_coverage"], 1.0))

    # --- Pagination pins the release and is stable.
    p1 = service.observations_page("v1", "north", page=1, page_size=5)
    p2 = service.observations_page("v1", "north", page=2, page_size=5)
    check("pagination total=6, page1=5 rows, page2=1 row", p1["total"] == 6 and len(p1["rows"]) == 5 and len(p2["rows"]) == 1 and p2["page"] == 2)
    check("pagination pages carry the pinned release id", all(row is not None for row in p1["rows"]) and p1["release_id"] == "v1" and p2["release_id"] == "v1")
    check("page window reports next/previous correctly", p1["next_page"] == 2 and p2["next_page"] is None and p2["previous_page"] == 1)

    # --- Exports correspond to the same issued version.
    csv_v2_south = service.export_observations_csv("v2", "south")
    csv_v1_south = service.export_observations_csv("v1", "south")
    csv_v3_summary = service.export_summary_csv("v3")
    check("v2 south CSV has the two remaining persons and no p_move", "p_s1" in csv_v2_south and "p_s2" in csv_v2_south and "p_move" not in csv_v2_south)
    check("v1 south CSV still contains moved p_move", "p_move" in csv_v1_south)
    check("v3 summary CSV marks east/west conflict and north ok", "conflict" in csv_v3_summary and "north" in csv_v3_summary and "40" in csv_v3_summary)

    # --- New releases do not mutate old ones.
    v1_again = service.get_release("v1")
    check("v1 snapshot immutable after v2/v3 issuance", v1_again["regions"]["north"]["p50"] == 40 and v1_again["regions"]["south"]["p50"] == 25 and v1_again["release_id"] == "v1")
    check("release listing order is v1, v2, v3", [item["release_id"] for item in service.list_releases(PERIOD_ID)] == ["v1", "v2", "v3"])


def run_http_checks() -> None:
    """Smoke-test the Datasette plugin routes with the canonical service."""

    async def _probe() -> list[tuple[str, bool, str]]:
        from datasette.app import Datasette

        service = build_demo_service()
        ds = Datasette()
        await ds.invoke_startup()
        ds._gsb_survey_service = service  # type: ignore[attr-defined]
        client = ds.client
        results: list[tuple[str, bool, str]] = []

        async def get(path: str):
            return await client.get(path)

        response = await get("/-/survey.json")
        results.append(("HTTP /-/survey.json lists 3 releases", response.status_code == 200 and len(response.json()["releases"]) == 3, f"status={response.status_code}"))

        response = await get("/-/survey/releases/v1.json")
        results.append(("HTTP v1 release JSON north P50=40", response.status_code == 200 and response.json()["release"]["regions"]["north"]["p50"] == 40, f"status={response.status_code}"))

        response = await get("/-/survey/releases/v3/regions/west.json")
        body = response.json()
        results.append(("HTTP v3 west JSON conflict withheld", response.status_code == 200 and body["region"]["quantile_status"] == "conflict" and body["region"]["p50"] is None, f"status={response.status_code}"))

        response = await get("/-/survey/releases/v1/regions/north/observations.json?page=2&page_size=5")
        body = response.json()
        results.append(("HTTP paginated observations page 2", response.status_code == 200 and body["page"] == 2 and body["total"] == 6 and len(body["rows"]) == 1, f"status={response.status_code}"))

        response = await get("/-/survey/releases/v2/report.csv")
        csv_text = response.text
        results.append((
            "HTTP summary CSV pinned to v2 (south P50=50, four regions)",
            response.status_code == 200
            and "region_id" in csv_text
            and csv_text.count("\n") >= 5
            and any(line.startswith("v2,") and ",south," in line and ",ok,50,60," in line for line in csv_text.splitlines()),
            f"status={response.status_code}",
        ))

        response = await get("/-/survey/releases/v1/regions/south/observations.csv")
        results.append(("HTTP region observations CSV keeps old attribution", response.status_code == 200 and "p_move" in response.text, f"status={response.status_code}"))

        response = await get("/-/survey")
        results.append(("HTTP HTML board renders", response.status_code == 200 and "地区调查" in response.text, f"status={response.status_code}"))

        response = await get("/-/survey/releases/v3/regions/east")
        results.append(("HTTP region HTML renders explanation", response.status_code == 200 and "b-dual-west" in response.text and "冲突" in response.text, f"status={response.status_code}"))

        response = await get("/-/survey/releases/missing.json")
        results.append(("HTTP unknown release returns 404 JSON", response.status_code == 404, f"status={response.status_code}"))

        ds.close()
        return results

    for name, ok, detail in asyncio.run(_probe()):
        CHECKS.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))


def cmd_verify() -> int:
    service = build_demo_service()
    run_contract_checks(service)

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "roundtrip.db"
        file_service = build_demo_service(str(db_path))
        reopened = SurveyService.at_path(str(db_path))
        releases = [item["release_id"] for item in reopened.list_releases(PERIOD_ID)]
        check("file-backed store round-trips v1/v2/v3", releases == ["v1", "v2", "v3"], str(releases))
        check("file-backed v3 west conflict persists", reopened.region_report("v3", "west")["region"]["quantile_status"] == "conflict")
        file_service.close()
        reopened.close()

    run_http_checks()

    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed.")
    if failed:
        print("FAILED:")
        for name in failed:
            print(f"  - {name}")
        return 1
    print("All survey contract checks passed.")
    return 0


def cmd_init(path: Path) -> int:
    if path.exists():
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(path) + suffix) if suffix else path
            if candidate.exists():
                candidate.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    service = build_demo_service(str(path))
    print(f"Wrote canonical scenario with releases v1/v2/v3 to {path}")
    print(f"Serve the board with:\n  .venv/bin/datasette serve {path}")
    print("Then open http://localhost:8000/-/survey")
    print("The plugin auto-discovers a Datasette database containing survey tables;")
    print("you can also set DATASETTE_SURVEY_DB=" + str(path) + ".")
    service.close()
    return 0


def cmd_report(path: Path | None) -> int:
    service = build_demo_service(str(path)) if path else build_demo_service()
    try:
        for release_id in ("v1", "v2", "v3"):
            release = service.get_release(release_id)
            print(f"\n=== {release_id}: {release['label']} ===")
            for region_id in release["region_order"]:
                region = release["regions"][region_id]
                print(
                    f"  {region_id:6s} frame={region['frame_count']}/{region['frame_weight']} "
                    f"confirmed={region['confirmed_count']}/{region['covered_weight']} "
                    f"hc={region['headcount_coverage']:.4f} wc={region['weight_coverage']:.4f} "
                    f"status={region['quantile_status']} p50={region['p50']} p95={region['p95']} "
                    f"interval50={region['quantile_interval']['p50']} interval95={region['quantile_interval']['p95']} "
                    f"conflicts={region['conflict_count']}"
                )
    finally:
        service.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else "verify"
    if command == "verify":
        return cmd_verify()
    if command == "init":
        path = Path(argv[1]) if len(argv) > 1 else DEFAULT_DB_PATH
        return cmd_init(path)
    if command == "report":
        path = Path(argv[1]) if len(argv) > 1 else None
        return cmd_report(path)
    print(f"unknown command: {command!r}; use verify | init [PATH] | report [PATH]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
