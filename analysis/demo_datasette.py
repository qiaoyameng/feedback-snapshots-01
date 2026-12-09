#!/usr/bin/env python3
"""End-to-end method validation on a LABELED mini scenario.

This script does NOT touch the sealed production fixture.  It builds a small
SQLite database that contains the four verbatim 小样 pairs from the task
statement plus synthetic, clearly-labeled trap records (unsigned maintenance
draft, duplicate display-seq / different device, late run vote, two mutually
exclusive equal-weight corrections).  It then:

  1. queries REAL Datasette (in-process ASGI, same app/API as `datasette serve`)
     through paginated JSON at several page sizes and via CSV export;
  2. proves the collected full set is invariant to page size;
  3. runs the canonical validity+composite-key pairing and independent Pearson;
  4. reconstructs the old-report reading/joining behavior and shows the distortion;
  5. evaluates the two exclusive correction branches as a separate ambiguity.

Run:  .venv/bin/python analysis/demo_datasette.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from dataclasses import asdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from recompute import (  # noqa: E402
    Reading, audit_pairings, pearson_moment, write_outputs,
)
from datasette_fetch import fetch_table_csv, fetch_table_json  # noqa: E402

DEMO_DIR = os.path.join(HERE, "demo")
OUT_DIR = os.path.join(HERE, "out", "demo")
DB_PATH = os.path.join(DEMO_DIR, "mini_scenario.db")
CUTOFF = 1_796_800_000.0  # arbitrary sign-off cutoff after all approved_at


def build_db() -> None:
    os.makedirs(DEMO_DIR, exist_ok=True)
    os.makedirs(OUT_DIR, exist_ok=True)
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    con = sqlite3.connect(DB_PATH)
    con.executescript(
        """
        CREATE TABLE temperature (
          temp_id TEXT PRIMARY KEY,
          device_id TEXT NOT NULL,
          model TEXT NOT NULL,
          batch_no TEXT NOT NULL,
          run_no TEXT,
          display_seq TEXT,
          value REAL NOT NULL,
          version TEXT NOT NULL,
          audit_status TEXT NOT NULL,
          approved_at REAL,
          revoked_at REAL,
          correction_id TEXT,
          note TEXT
        );
        CREATE TABLE energy_current (
          energy_id TEXT PRIMARY KEY,
          device_id TEXT NOT NULL,
          model TEXT NOT NULL,
          batch_no TEXT NOT NULL,
          run_no TEXT,
          display_seq TEXT,
          value REAL NOT NULL,
          version TEXT NOT NULL,
          audit_status TEXT NOT NULL,
          approved_at REAL,
          revoked_at REAL,
          correction_id TEXT,
          note TEXT
        );
        CREATE TABLE energy_old (
          energy_id TEXT PRIMARY KEY,
          device_id TEXT NOT NULL,
          model TEXT NOT NULL,
          batch_no TEXT NOT NULL,
          run_no TEXT,
          display_seq TEXT,
          value REAL NOT NULL,
          version TEXT NOT NULL,
          audit_status TEXT NOT NULL,
          approved_at REAL,
          note TEXT
        );
        CREATE TABLE correction_register (
          correction_id TEXT PRIMARY KEY,
          target_table TEXT NOT NULL,
          target_record_id TEXT NOT NULL,
          field TEXT NOT NULL,
          proposed_value REAL NOT NULL,
          caliber TEXT NOT NULL,
          weight INTEGER NOT NULL,
          authority TEXT NOT NULL,
          status TEXT NOT NULL
        );
        """
    )
    # ---- Verbatim 小样 canonical temperature rows (values fixed by prompt) ----
    temp_rows = [
        ("A-T1", "DEV-A1", "A", "B0", "R1", "1", 1.0, "v1", "approved", 1000.0, None, None, "prompt小样 A型第1对温度"),
        ("A-T2", "DEV-A2", "A", "B0", "R1", "2", 2.0, "v2", "approved", 1002.0, None, "CORR-T-A2-01", "prompt小样 A型第2对温度(更正号后有效版)"),
        ("B-T1", "DEV-B1", "B", "B0", "R1", "1", 10.0, "v1", "approved", 1000.0, None, None, "prompt小样 B型第1对温度"),
        ("B-T2", "DEV-B2", "B", "B0", "R1", "2", 11.0, "v1", "approved", 1000.0, None, None, "prompt小样 B型第2对温度"),
        # ---- Synthetic trap scaffolding (values NOT from the prompt) ----
        ("A-T3", "DEV-A3", "A", "B0", "R2", "3", 3.0, "v1", "approved", 1003.0, None, None, "方法演示:后补测次对的温度侧"),
        ("A-T2-DRAFT", "DEV-A2", "A", "B0", "R1", "2", 0.4, "v9-draft", "draft", None, None, None, "方法演示:维修未签稿(数值为占位)"),
        ("X-T-SEQ2", "DEV-X9", "C", "B0", "R1", "2", 7.7, "v1", "approved", 1001.0, None, None, "方法演示:相同显示序号2但设备不同"),
    ]
    con.executemany("INSERT INTO temperature VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", temp_rows)

    energy_rows = [
        ("A-E1", "DEV-A1", "A", "B0", "R1", "1", 20.0, "v1", "approved", 1000.0, None, None, "prompt小样 A型第1对能耗"),
        ("A-E2", "DEV-A2", "A", "B0", "R1", "2", 21.0, "v2", "approved", 1002.0, None, "CORR-E-A2-01", "prompt小样 A型第2对能耗"),
        ("B-E1", "DEV-B1", "B", "B0", "R1", "1", 2.0, "v1", "approved", 1000.0, None, None, "prompt小样 B型第1对能耗"),
        ("B-E2", "DEV-B2", "B", "B0", "R1", "2", 3.0, "v1", "approved", 1000.0, None, None, "prompt小样 B型第2对能耗"),
        ("A-E3", "DEV-A3", "A", "B0", "R2", "3", 22.0, "v1", "approved", 1004.0, None, None, "方法演示:晚到的实际测次一票"),
    ]
    con.executemany("INSERT INTO energy_current VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", energy_rows)
    # Old frozen report snapshot: the late A3 energy vote is absent.
    old_rows = [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[12])
                for r in energy_rows if r[0] != "A-E3"]
    con.executemany(
        "INSERT INTO energy_old (energy_id,device_id,model,batch_no,run_no,display_seq,"
        "value,version,audit_status,approved_at,note) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        old_rows)

    # Two mutually exclusive, same-weight corrections under one sign-off caliber.
    corr_rows = [
        ("AMB-B1-A", "temperature", "B-T1", "value", 9.0, "CALIBER-2026-12-10", 1, "source-alpha", "approved"),
        ("AMB-B1-B", "temperature", "B-T1", "value", 11.0, "CALIBER-2026-12-10", 1, "source-beta", "approved"),
    ]
    con.executemany("INSERT INTO correction_register VALUES (?,?,?,?,?,?,?,?,?)", corr_rows)
    con.commit()
    con.close()


def _readings_from_rows(rows: list[dict], side: str, source: str) -> list[Reading]:
    out = []
    for r in rows:
        out.append(Reading(
            side=side, record_id=str(r.get("temp_id") or r.get("energy_id")),
            device_id=str(r["device_id"]), model=str(r["model"]),
            batch_no=str(r["batch_no"]), run_no=str(r.get("run_no") or ""),
            display_seq=(str(r["display_seq"]) if r.get("display_seq") is not None else None),
            value=float(r["value"]), version=str(r["version"]),
            audit_status=str(r["audit_status"]),
            approved_at=float(r["approved_at"]) if r.get("approved_at") is not None else None,
            revoked_at=float(r["revoked_at"]) if r.get("revoked_at") is not None else None,
            correction_id=(str(r["correction_id"]) if r.get("correction_id") else None),
            source=source,
        ))
    return out


async def datasette_pagination_check(ds_app) -> dict:
    report: dict = {"sizes": {}}
    for table in ("temperature", "energy_current"):
        sql_con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        expected_ids = {r[0] for r in sql_con.execute(f'SELECT {"temp_id" if table=="temperature" else "energy_id"} FROM {table}')}
        sql_con.close()
        size_results = {}
        for size in (1, 2, 3, 5, 100):
            rows, trace = await fetch_table_json(ds_app, os.path.basename(DB_PATH).split(".")[0],
                                                 table, page_size=size)
            got_ids = {r.get("temp_id") or r.get("energy_id") for r in rows}
            size_results[str(size)] = {
                "rows_collected": len(rows),
                "pages": len(trace),
                "page_trace": trace,
                "matches_sql_full_set": got_ids == expected_ids,
                "unique_ids": len(got_ids),
            }
        csv_rows = await fetch_table_csv(ds_app, os.path.basename(DB_PATH).split(".")[0], table)
        csv_ids = {r.get("temp_id") or r.get("energy_id") for r in csv_rows}
        report[table] = {
            "sql_count": len(expected_ids),
            "by_page_size": size_results,
            "csv_export_rows": len(csv_rows),
            "csv_matches_sql": csv_ids == expected_ids,
            "page_size_invariant": all(v["matches_sql_full_set"] for v in size_results.values()),
        }
        with open(os.path.join(OUT_DIR, f"datasette_{table}_pages.json"), "w", encoding="utf-8") as fh:
            json.dump(report[table], fh, ensure_ascii=False, indent=2)
    return report


def old_report_simulation() -> dict:
    """Explicit reconstruction of the OLD report's buggy sample.

    Values for the draft and the colliding device are synthetic placeholders
    defined by this demo; the prompt fixes only the four canonical 小样 pairs.
    """
    # OLD mechanism 1: page-size change made the unsigned A2 draft read first,
    # so the old report carried draft temperature 0.4 for the A-second pair.
    old_a = [("A1", 1.0, 20.0), ("A2-draft-first", 0.4, 21.0)]
    # OLD mechanism 2: join on display_seq alone lets the same sequence '2'
    # from DEV-X9 (different device) collide; the old grouped page mixed it
    # with the B-side seq-2 energy (3.0).  Show the resulting cross-device pair.
    old_cross = [("SEQ2-collision", 7.7, 3.0)]
    old_all = old_a + old_cross
    r_a_old = pearson_moment([t for _, t, e in old_a], [e for _, t, e in old_a])
    r_all_old = pearson_moment([t for _, t, e in old_all], [e for _, t, e in old_all])
    return {
        "note": "Illustrative OLD-report reconstruction; draft/collision values are demo placeholders.",
        "old_a_pairs": [{"pair": k, "temperature": t, "energy": e} for k, t, e in old_a],
        "old_a_pearson_r": round(r_a_old, 6),
        "cross_device_seq_collision_pairs": [{"pair": k, "temperature": t, "energy": e} for k, t, e in old_cross],
        "old_all_pearson_r": round(r_all_old, 6),
        "mechanism_effect": "Draft-first flips the A-layer sign at n=2 (+1 canonical -> -1 old); "
                            "display-seq-only joining injects a cross-device point and moves the pooled r.",
    }


def ambiguity_branches(canonical_stats: dict) -> dict:
    """Two exclusive equal-weight corrections on B-T1 (temperature=10)."""
    base_b = [(10.0, 2.0), (11.0, 3.0)]          # determined (base approved row)
    branches = {}
    for cid, new_t in (("AMB-B1-A", 9.0), ("AMB-B1-B", 11.0)):
        b = [(new_t, 2.0), (11.0, 3.0)]
        r_b = pearson_moment([x[0] for x in b], [x[1] for x in b]) if len({x[0] for x in b}) > 1 else float("nan")
        # Pooled: A toy pairs + B branch.
        all_t = [1.0, 2.0] + [x[0] for x in b]
        all_e = [20.0, 21.0] + [x[1] for x in b]
        r_all = pearson_moment(all_t, all_e)
        branches[cid] = {
            "corrected_B_T1_temperature": new_t,
            "B_layer_n": 2,
            "B_layer_pearson_r": (None if r_b != r_b else round(r_b, 6)),
            "overall_n": 4,
            "overall_pearson_r": round(r_all, 6),
            "direction_vs_determined": "same negative overall" if r_all < 0 else "FLIPS",
        }
    return {
        "caliber": "CALIBER-2026-12-10",
        "rule": "Two mutually exclusive corrections with equal weight/authority; neither is merged "
                "into the determined set. Both branches are reported and the ambiguity is flagged if "
                "sample membership or any layer/overall direction changes.",
        "determined_B_layer_r": canonical_stats["by_layer"]["B"]["pearson_r"],
        "determined_overall_r": canonical_stats["overall"]["pearson_r"],
        "branches": branches,
        "material": any(v["B_layer_pearson_r"] is None or
                         v["B_layer_pearson_r"] != canonical_stats["by_layer"]["B"]["pearson_r"]
                         for v in branches.values()),
    }


async def main() -> int:
    build_db()
    import httpx
    from datasette.app import Datasette

    ds = Datasette([DB_PATH])
    await ds.invoke_startup()
    app = ds.app()

    # ---- Real Datasette pagination / export checks ----
    page_report = await datasette_pagination_check(app)
    print("pagination invariance:",
          {t: page_report[t]["page_size_invariant"] for t in ("temperature", "energy_current")})

    # Pull the canonical full sets THROUGH Datasette pagination (size 50).
    temp_rows, _ = await fetch_table_json(app, "mini_scenario", "temperature", page_size=50)
    energy_rows, _ = await fetch_table_json(app, "mini_scenario", "energy_current", page_size=50)
    temp_readings = _readings_from_rows(temp_rows, "temp", "datasette:/mini_scenario/temperature")
    energy_readings = _readings_from_rows(energy_rows, "energy", "datasette:/mini_scenario/energy_current")

    canonical = audit_pairings(temp_readings, energy_readings, cutoff=CUTOFF)
    paths = write_outputs(canonical, os.path.join(OUT_DIR, "canonical"),
                          meta={"mode": "method_demo", "db": DB_PATH})
    stats = canonical.statistics()

    # Old frozen version: energy_old has no A3 late vote; pair against the
    # same (trap-contaminated) temperature table through the audit engine.
    old_energy_rows = (await fetch_table_json(app, "mini_scenario", "energy_old", page_size=50))[0]
    old_energy_readings = _readings_from_rows(old_energy_rows, "energy", "datasette:/mini_scenario/energy_old")
    old_canonical_audit = audit_pairings(temp_readings, old_energy_readings, cutoff=CUTOFF)
    old_stats = old_canonical_audit.statistics()

    old_sim = old_report_simulation()
    amb = ambiguity_branches(stats)

    summary = {
        "what_this_is": "Method validation on labeled mini data; the four prompt 小样 pairs are the only fixed values.",
        "datasette_pagination": page_report,
        "canonical_completed_statistics": {
            "overall": {k: stats["overall"][k] for k in ("valid_pairs", "pearson_r")},
            "by_layer": {m: {"valid_pairs": b["valid_pairs"], "pearson_r": b["pearson_r"]}
                         for m, b in stats["by_layer"].items()},
            "exception_counts": stats["exception_counts"],
        },
        "canonical_pair_ids": [p["pair_id"] for p in stats["overall"]["pairs"]],
        "old_frozen_version_audit": {
            "overall": {k: old_stats["overall"][k] for k in ("valid_pairs", "pearson_r")},
            "by_layer": {m: {"valid_pairs": b["valid_pairs"], "pearson_r": b["pearson_r"]}
                         for m, b in old_stats["by_layer"].items()},
            "missing": old_stats["missing_counterpart"],
        },
        "old_report_naive_simulation": old_sim,
        "ambiguity": amb,
        "artifacts": paths,
    }
    with open(os.path.join(OUT_DIR, "demo_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    print(json.dumps(summary["canonical_completed_statistics"], ensure_ascii=False, indent=2))
    print("old frozen audit:", json.dumps(summary["old_frozen_version_audit"], ensure_ascii=False, indent=2)[:1200])
    print("old naive sim:", json.dumps(old_sim, ensure_ascii=False, indent=2))
    print("ambiguity:", json.dumps(amb, ensure_ascii=False, indent=2))
    print("artifacts:", json.dumps(paths, ensure_ascii=False))

    # Hard assertions for the method.
    assert page_report["temperature"]["page_size_invariant"]
    assert page_report["energy_current"]["page_size_invariant"]
    assert page_report["temperature"]["csv_matches_sql"]
    assert stats["by_layer"]["A"]["valid_pairs"] == 3  # toy A1,A2 + late A3
    assert stats["by_layer"]["A"]["pearson_r"] == 1.0
    assert stats["by_layer"]["B"]["valid_pairs"] == 2
    assert stats["by_layer"]["B"]["pearson_r"] == 1.0
    # The unsigned draft and the seq-collision device must NOT be paired.
    temp_ids_in_pairs = {p["temp_record_id"] for p in stats["overall"]["pairs"]}
    assert "A-T2-DRAFT" not in temp_ids_in_pairs
    assert "X-T-SEQ2" not in temp_ids_in_pairs
    assert any(e["reason"] == "missing_energy_side" and e["temp_record_id"] == "X-T-SEQ2"
               for e in stats["missing_counterpart"])
    assert any(u["record_id"] == "A-T2-DRAFT" and u["audit_status"] == "draft"
               for u in stats["unapproved"])
    print("\nDEMO ASSERTIONS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
