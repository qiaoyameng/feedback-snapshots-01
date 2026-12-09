"""工单时效诊断包测试：题面关键不变量 + 重建/复查/分片/Datasette 端到端。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PKG_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_DIR))

from diag import acceptance, core  # noqa: E402


@pytest.fixture(scope="module")
def built_db(tmp_path_factory) -> Path:
    db_path = tmp_path_factory.mktemp("diag") / "workorder_diagnostic.db"
    core.build_database(db_path)
    return db_path


def test_acceptance_checks_all_pass_on_built_db(built_db: Path):
    checks = acceptance.run_readonly_checks(built_db)
    failed = [f"{c.check_id} {c.name}: {c.detail}" for c in checks if not c.passed]
    assert not failed, "\n".join(failed)
    recheck = acceptance.run_recheck_immutability_check(built_db)
    assert recheck.passed, recheck.detail


def test_headline_exact_numbers(built_db: Path):
    conn = core.connect(built_db)
    try:
        r1 = acceptance._snap(conn, acceptance.R1, acceptance.ORDER_A)
        r2 = acceptance._snap(conn, acceptance.R2, acceptance.ORDER_A)
        assert r1["state_class"] == "TRUE_CLOSED"
        assert (r1["closed_segment_minutes"], r1["open_segment_minutes"]) == (120, 0)
        assert r2["state_class"] == "IN_TRANSIT"
        assert (r2["closed_segment_minutes"], r2["open_segment_minutes"]) == (120, 180)
        rel = {r["release_id"]: r for r in conn.execute("SELECT * FROM releases")}
        assert rel[acceptance.R1]["business_cutoff_at"] == rel[acceptance.R2]["business_cutoff_at"]
        assert rel[acceptance.R1]["evidence_cutoff_at"] < rel[acceptance.R2]["evidence_cutoff_at"]
    finally:
        conn.close()


def test_b_order_late_audit_distinction(built_db: Path):
    conn = core.connect(built_db)
    try:
        b1 = acceptance._snap(conn, acceptance.R1, acceptance.ORDER_B)
        b2 = acceptance._snap(conn, acceptance.R2, acceptance.ORDER_B)
        assert b1["state_class"] == "CLOSED_PENDING_AUDIT"
        assert b1["true_closed_minutes"] == 0
        assert b2["state_class"] == "TRUE_CLOSED"
        assert b2["true_closed_minutes"] == 220
        late = conn.execute(
            "SELECT delay_minutes_vs_signoff FROM v_late_tickets "
            "WHERE release_id=? AND ticket_id='TKT-B-AUDIT'",
            (acceptance.R1,),
        ).fetchone()
        assert late["delay_minutes_vs_signoff"] == 1335
    finally:
        conn.close()


def test_build_is_deterministic(tmp_path: Path):
    db1 = tmp_path / "a.db"
    db2 = tmp_path / "b.db"
    core.build_database(db1)
    core.build_database(db2)

    def logical_dump(path: Path) -> dict:
        conn = core.connect(path)
        try:
            out = {}
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            for table in tables:
                cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]
                rows = [
                    dict(zip(cols, row))
                    for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")
                ]
                out[table] = rows
            return out
        finally:
            conn.close()

    assert logical_dump(db1) == logical_dump(db2)


def test_recheck_only_appends_new_release(tmp_path: Path):
    db = tmp_path / "base.db"
    core.build_database(db)
    conn = core.connect(db)
    before = {
        r["release_id"]: core.release_snapshot_digest(conn, r["release_id"])
        for r in conn.execute("SELECT release_id FROM releases")
    }
    conn.close()

    report = core.apply_recheck(db)
    assert report["all_old_unchanged"] is True
    assert set(report["old_releases_unchanged"]) == {acceptance.R1, acceptance.R2, acceptance.R3}

    conn = core.connect(db)
    try:
        after = {
            r["release_id"]: core.release_snapshot_digest(conn, r["release_id"])
            for r in conn.execute("SELECT release_id FROM releases")
        }
        for rid in (acceptance.R1, acceptance.R2, acceptance.R3):
            assert before[rid] == after[rid]
        assert acceptance.R4 in after
        r4_a = acceptance._snap(conn, acceptance.R4, acceptance.ORDER_A)
        assert r4_a["state_class"] == "IN_TRANSIT"
        assert r4_a["open_segment_minutes"] == 180
        # 复查票只属于 D01
        d02_review = conn.execute(
            "SELECT COUNT(*) c FROM tickets WHERE batch_id IS NOT NULL AND department_id!='D01'"
        ).fetchone()["c"]
        assert d02_review == 0
    finally:
        conn.close()

    # 幂等：再次执行不产生重复 R4/票
    report2 = core.apply_recheck(db)
    conn = core.connect(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM releases WHERE release_id=?", (acceptance.R4,)
        ).fetchone()["c"] == 1
        assert conn.execute(
            "SELECT COUNT(*) c FROM tickets WHERE batch_id='RV-20261210-D01'"
        ).fetchone()["c"] == 2
        assert report2["all_old_unchanged"] is True
    finally:
        conn.close()


def test_shard_isolation_and_indexed_point_lookup(tmp_path: Path):
    shard_dir = tmp_path / "shards"
    core.build_database(shard_dir / "dept_d01.db", department_filter="D01")
    core.build_database(shard_dir / "dept_d02.db", department_filter="D02")
    checks = acceptance.run_shard_checks(shard_dir)
    failed = [f"{c.check_id}: {c.detail}" for c in checks if not c.passed]
    assert not failed, "\n".join(failed)


def test_order_trace_contains_each_versions_tickets(built_db: Path):
    trace = acceptance.order_trace(built_db, acceptance.ORDER_A)
    codes = {v["release_code"]: v for v in trace["versions"]}
    assert codes["R1"]["state_class"] == "TRUE_CLOSED"
    assert codes["R2"]["open_segment_minutes"] == 180
    provenance_pairs = {(p["release_code"], p["ticket_id"]) for p in trace["provenance"]}
    assert ("R1", "TKT-A-ISSUE1") in provenance_pairs
    assert ("R2", "TKT-A-REOPEN") in provenance_pairs
    assert any("PRIMARY KEY" in line for line in trace["query_plan"])


pytest.importorskip("datasette")
httpx = pytest.importorskip("httpx")
from datasette.app import Datasette  # noqa: E402


async def test_datasette_inprocess_board_canned_and_rows(tmp_path: Path):
    """以 ASGI 直连方式驱动真实 Datasette（无需绑定 TCP 端口）。

    覆盖：插件诊断台页面/API、metadata 罐头查询（由插件 startup 注册）、
    工单票证行页，以及题面关键数字在 HTTP 层的呈现。
    """
    db_path = tmp_path / "workorder_diagnostic.db"
    core.build_database(db_path)
    metadata = json.loads((PKG_DIR / "metadata.json").read_text(encoding="utf-8"))
    ds = Datasette(
        [str(db_path)],
        metadata=metadata,
        plugins_dir=str(PKG_DIR / "datasette_plugin"),
    )
    await ds.invoke_startup()
    transport = httpx.ASGITransport(app=ds.app())
    async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
        response = await client.get("/workorder")
        assert response.status_code == 200
        board = response.text
        for token in (
            "工单时效诊断台", "180", "120", "TKT-A-REOPEN", "TKT-B-AUDIT",
            "迟签", "被排除的在途", "真正的已结耗时",
        ):
            assert token in board, token

        api_response = await client.get(
            "/workorder/api?release=REL-20261202-NOON"
        )
        assert api_response.status_code == 200
        api = api_response.json()
        assert api["selected"] == "REL-20261202-NOON"
        a_r1 = next(
            row for row in api["key_board"] if row["order_id"] == acceptance.ORDER_A
        )
        assert a_r1["state_class"] == "TRUE_CLOSED"
        assert a_r1["closed_segment_minutes"] == 120

        canned = await client.get(
            "/workorder_diagnostic/key_cases_compare.json?_shape=array"
        )
        assert canned.status_code == 200, canned.text[:300]
        a_rows = [
            row for row in canned.json() if row["order_id"] == acceptance.ORDER_A
        ]
        assert any(
            row["release_code"] == "R1" and row["closed_segment_minutes"] == 120
            for row in a_rows
        )
        assert any(
            row["release_code"] == "R2" and row["open_segment_minutes"] == 180
            for row in a_rows
        )

        trace = await client.get(
            "/workorder_diagnostic/ticket_provenance.json"
            "?order_id=WO-20261201-007&_shape=array"
        )
        assert trace.status_code == 200, trace.text[:300]
        assert any(
            row["ticket_id"] == "TKT-A-REOPEN" and row["release_code"] == "R2"
            for row in trace.json()
        )

        excluded = await client.get(
            "/workorder_diagnostic/excluded_intransit.json?_shape=array"
        )
        assert excluded.status_code == 200
        assert any(
            row["release_code"] == "R1"
            and row["excluded_in_transit_minutes"] == 180
            for row in excluded.json()
        )

        bridge = await client.get(
            "/workorder_diagnostic/panel_bridge.json?_shape=array"
        )
        assert bridge.status_code == 200
        bridge_row = bridge.json()[0]
        assert bridge_row["legacy_now_closed_minutes"] == 1965
        assert bridge_row["r1_intransit_minutes"] == 500
        assert bridge_row["r2_intransit_minutes"] == 680
        assert bridge_row["r1_excluded_intransit_minutes"] == 180

        row_page = await client.get("/workorder_diagnostic/tickets/TKT-A-REOPEN")
        assert row_page.status_code == 200
        assert "重开票" in row_page.text

