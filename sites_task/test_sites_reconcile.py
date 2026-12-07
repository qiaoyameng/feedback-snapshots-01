"""GSB1109-PERSONAL-62853 交付流水线的端到端验证。

直接调用 ``sites_reconcile`` 的库函数，在 ``tmp_path`` 中生成两套轻量来件、
事故库与对账仓库，并断言任务要求的四类可查事实与原子性保证。

运行：
    .venv/bin/python -m pytest -q sites_task/test_sites_reconcile.py
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

TASK_DIR = Path(__file__).resolve().parent
if str(TASK_DIR) not in sys.path:
    sys.path.insert(0, str(TASK_DIR))

import sites_reconcile as sr  # noqa: E402


@pytest.fixture()
def built(tmp_path):
    sr.build_deliverables(tmp_path)
    result = sr.replay_all(tmp_path, reset=True)
    return tmp_path, result


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def test_two_lightweight_incoming_files_share_name_and_table(built):
    root, _ = built
    paths = sr.deliverable_paths(root)
    inbox_a, inbox_b = paths["inbox_a"], paths["inbox_b"]
    assert inbox_a.name == inbox_b.name == "sites.sqlite"
    assert inbox_a.is_file() and inbox_b.is_file()
    assert inbox_a.stat().st_size < 20_000 and inbox_b.stat().st_size < 20_000
    for path in (inbox_a, inbox_b, paths["hist_a"], paths["hist_b"], paths["incident"]):
        conn = _connect(path)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            assert "sites" in tables
        finally:
            conn.close()


def test_one_source_reorders_columns_other_splits_granularity(built):
    root, _ = built
    paths = sr.deliverable_paths(root)

    def columns(path):
        conn = _connect(path)
        try:
            return [r[1] for r in conn.execute("PRAGMA table_info(sites)")]
        finally:
            conn.close()

    assert columns(paths["hist_a"]) == ["site_id", "site_name", "region", "opened_at"]
    assert columns(paths["inbox_a"]) == ["region", "site_name", "site_id", "opened_at", "tier"]

    conn = _connect(paths["inbox_b"])
    try:
        manifest = conn.execute("SELECT * FROM _source_manifest").fetchone()
        assert manifest["edition_id"] == "B-2.0" and manifest["grain"] == "site_partition"
        rows = [dict(r) for r in conn.execute("SELECT * FROM sites ORDER BY partition_id")]
    finally:
        conn.close()
    assert [r["partition_code"] for r in rows] == ["P1", "P2", "MAIN"]
    split = [r for r in rows if r["parent_site_id"] == 1]
    assert sum(r["capacity"] for r in split) == 100  # 与 B-1.0 旧站容量守恒
    conn = _connect(paths["hist_b"])
    try:
        old = conn.execute("SELECT capacity FROM sites WHERE id=1").fetchone()["capacity"]
    finally:
        conn.close()
    assert old == 100

    conn = _connect(paths["incident"])
    try:
        assert conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 12
        assert conn.execute("SELECT COUNT(*) FROM _legacy_job_log").fetchone()[0] == 5
    finally:
        conn.close()


def test_final_replay_registers_exactly_the_two_actual_versions(built):
    root, result = built
    report = result["report"]
    final_run = report["final_run_id"]
    versions = [v for v in report["source_versions"] if v["run_id"] == final_run]
    assert {(v["source_code"], v["edition_id"], v["grain"]) for v in versions} == {
        ("A", "A-2.0", "site"),
        ("B", "B-2.0", "site_partition"),
    }
    paths = sr.deliverable_paths(root)
    by_code = {v["source_code"]: v for v in versions}
    assert Path(by_code["A"]["source_path"]) == paths["inbox_a"].resolve()
    assert Path(by_code["B"]["source_path"]) == paths["inbox_b"].resolve()
    for v in versions:
        assert v["file_sha256"] == sr.sha256_file(Path(v["source_path"]))
    assert report["all_checks_passed"] is True


def test_column_mapping_is_name_based_and_records_reorder_evidence(built):
    _, result = built
    report = result["report"]
    final_run = report["final_run_id"]
    maps = [m for m in report["column_mappings"] if m["run_id"] == final_run]
    assert all(m["canonical_field"] for m in maps)
    a_map = {m["source_column"]: m for m in maps if m["source_code"] == "A"}
    assert a_map["site_id"]["canonical_field"] == "site_key"
    assert a_map["site_id"]["source_ordinal"] == 2  # A-2.0 中位于第 3 列（0-based 2）
    assert a_map["region"]["source_ordinal"] == 0
    assert "delta +2" in a_map["site_id"]["mapping_note"]  # 旧序位 0 -> 新序位 2
    b_map = {m["source_column"]: m for m in maps if m["source_code"] == "B"}
    assert b_map["parent_site_id"]["canonical_field"] == "parent_site_id"
    assert b_map["zone_code"]["canonical_field"] == "zone_code"


def test_each_run_logs_dimensions_actually_appended(built):
    _, result = built
    report = result["report"]
    before_run = result["before"]["run_id"]
    after_run = result["after"]["run_id"]
    appends = report["run_appends"]

    before_appended = {a["dim_key"] for a in appends
                       if a["run_id"] == before_run and a["action"] == "appended"}
    assert before_appended == {"A:1", "A:2", "A:3", "B:1", "B:2"}

    after_appended = {a["dim_key"] for a in appends
                      if a["run_id"] == after_run and a["action"] == "appended"}
    assert after_appended == {"A:4", "B:1:P1", "B:1:P2", "B:2:MAIN"}

    after_reuse = {(a["dim_key"], a["action"]) for a in appends if a["run_id"] == after_run}
    assert ("A:1", "enriched") in after_reuse
    assert ("A:2", "enriched") in after_reuse
    assert ("A:3", "enriched") in after_reuse
    assert ("B:1", "rollup_confirmed") in after_reuse
    assert ("B:2", "rollup_confirmed") in after_reuse

    assert {d["dim_key"] for d in report["dim_site"]} == {
        "A:1", "A:2", "A:3", "A:4", "B:1", "B:2"}
    assert {d["dim_key"] for d in report["dim_partition"]} == {
        "B:1:P1", "B:1:P2", "B:2:MAIN"}
    b1 = next(d for d in report["dim_site"] if d["dim_key"] == "B:1")
    assert b1["capacity"] == 100 and b1["partition_capacity_sum"] == 100


def test_every_dimension_facts_trace_to_real_source_rowids(built):
    root, result = built
    paths = sr.deliverable_paths(root)
    report = result["report"]
    conn = _connect(paths["warehouse"])
    source_conns: dict[str, sqlite3.Connection] = {}
    try:
        for lin in report["lineage"]:
            src_path = lin["source_path"]
            if src_path not in source_conns:
                source_conns[src_path] = _connect(Path(src_path))
            source_conn = source_conns[src_path]
            exists = source_conn.execute(
                "SELECT 1 FROM sites WHERE rowid = ?", (lin["source_rowid"],)).fetchone()
            assert exists is not None, lin
        # B-2 用 INTEGER PRIMARY KEY，分区 P1 的真实 rowid 即 101。
        p1_line = next(l for l in report["lineage"]
                        if l["dim_table"] == "dim_partition" and l["dim_key"] == "B:1:P1"
                        and l["role"] == "primary")
        assert p1_line["edition_id"] == "B-2.0" and p1_line["source_rowid"] == 101
        pointer = conn.execute("SELECT recon_id FROM current_reconciliation WHERE id=1").fetchone()[0]
        assert pointer == f"RECON-{report['final_run_id']}"
    finally:
        conn.close()
        for c in source_conns.values():
            c.close()


def test_pending_refs_and_legacy_forensics(built):
    _, result = built
    report = result["report"]
    open_pending = [p for p in report["pending_refs"] if p["status"] == "open"]
    types = {}
    for p in open_pending:
        types[p["ref_type"]] = types.get(p["ref_type"], 0) + 1
    assert types["cross_source_id_overlap"] >= 4  # 前后两个 run 各登记 A/B 编号 1、2 重叠
    assert types["legacy_unresolved"] == 1
    assert types["legacy_reorder_misaligned"] == 3

    traces = {t["legacy_rowid"]: t for t in report["legacy_traces"]}
    assert len(traces) == 12
    assert traces[12]["match_kind"] == "none"
    shifted = [t for t in report["legacy_traces"] if t["match_kind"] == "value_set_reorder"]
    assert {(t["matched_source_code"], t["matched_edition_id"]) for t in shifted} == {("A", "A-2.0")}
    exact = [t for t in report["legacy_traces"] if t["match_kind"] == "exact_tuple"]
    assert len(exact) == 8


def test_failed_run_rolls_back_and_keeps_last_reconciliation(built):
    root, _ = built
    paths = sr.deliverable_paths(root)

    def state():
        conn = _connect(paths["warehouse"])
        try:
            pointer = conn.execute(
                "SELECT recon_id FROM current_reconciliation WHERE id=1").fetchone()[0]
            counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("run", "source_version", "dim_site", "dim_partition",
                                "run_append", "pending_ref", "lineage", "reconciliation_version",
                                "legacy_trace")}
            checksum = conn.execute(
                "SELECT checksum FROM reconciliation_version "
                "WHERE recon_id=(SELECT recon_id FROM current_reconciliation)").fetchone()[0]
        finally:
            conn.close()
        return pointer, counts, checksum

    pointer_before, counts_before, checksum_before = state()
    with pytest.raises(RuntimeError, match="INJECTED_FAILURE"):
        sr.run_phase(
            paths["warehouse"], phase="simultaneous_replay",
            primaries=[("A", paths["inbox_a"]), ("B", paths["inbox_b"])],
            forensic=[("hist_a", paths["hist_a"]), ("hist_b", paths["hist_b"]),
                      ("legacy", paths["incident"])],
            label="测试注入失败", inject_failure=True,
        )
    pointer_after, counts_after, checksum_after = state()
    assert pointer_after == pointer_before
    assert counts_after == counts_before
    assert checksum_after == checksum_before


def test_idempotent_rerun_appends_no_dimensions(built):
    root, result = built
    paths = sr.deliverable_paths(root)
    rerun = sr.run_phase(
        paths["warehouse"], phase="simultaneous_replay",
        primaries=[("A", paths["inbox_a"]), ("B", paths["inbox_b"])],
        forensic=[("hist_a", paths["hist_a"]), ("hist_b", paths["hist_b"]),
                  ("legacy", paths["incident"])],
        label="测试幂等重放",
    )
    conn = _connect(paths["warehouse"])
    try:
        appended = conn.execute(
            "SELECT COUNT(*) FROM run_append WHERE run_id=? AND action='appended'",
            (rerun["run_id"],)).fetchone()[0]
        site_count = conn.execute("SELECT COUNT(*) FROM dim_site").fetchone()[0]
        part_count = conn.execute("SELECT COUNT(*) FROM dim_partition").fetchone()[0]
    finally:
        conn.close()
    assert appended == 0
    assert site_count == 6 and part_count == 3


def test_selfcheck_passes_in_fresh_directory(tmp_path):
    result = sr.run_selfcheck(tmp_path)
    assert result["selfcheck_passed"] is True
    assert result["failure_isolation"]["pointer_unchanged"] is True
    assert result["idempotent_rerun"]["idempotent"] is True
    assert result["race_detection"]["detected"] is True
