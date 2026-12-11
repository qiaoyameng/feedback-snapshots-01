"""Tests for the versioned reporting service.

The tests use temporary SQLite files rather than fixtures so they exercise the
same durability, WAL, and transaction paths as the demo.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from versioned_reporting import service as svc

PARK_BATCH = ["P-001"]
Q_BATCH = ["Q-001"]
U_BATCH = ["U-005"]
WINDOW = ("2026-12-01T00:00:00Z", "2026-12-31T23:59:59Z")


@pytest.fixture()
def db(tmp_path: Path) -> sqlite3.Connection:
    conn = svc.setup_demo_database(tmp_path / "demo.sqlite", unrelated=0)
    yield conn
    conn.close()


def _pending_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT id FROM receipt_line WHERE source_ref = 'RCV-U-005'").fetchone()
    assert row is not None
    return int(row["id"])


def _orig_p(conn: sqlite3.Connection) -> dict:
    return svc.publish_park_report(
        conn,
        "P",
        batch_codes=PARK_BATCH,
        received_from=WINDOW[0],
        received_to=WINDOW[1],
        at="2026-12-10T08:00:00.000000Z",
    )


def test_original_totals_and_tag_dedup(db: sqlite3.Connection) -> None:
    p = svc.publish_park_report(
        db,
        "P",
        batch_codes=PARK_BATCH,
        received_from=WINDOW[0],
        received_to=WINDOW[1],
        at="2026-12-10T08:00:00.000000Z",
    )
    q = svc.publish_park_report(db, "Q", batch_codes=Q_BATCH, at="2026-12-10T08:01:00.000000Z")
    u = svc.publish_unattributed_report(db, batch_codes=U_BATCH, at="2026-12-10T08:02:00.000000Z")

    assert p["warehouse_totals"] == {"A": 4, "B": 8}
    assert p["total_quantity"] == 12
    assert q["warehouse_totals"] == {"C": 7}
    assert u["total_quantity"] == 5

    p_lines = svc.query_version(db, p["version_id"], limit=50)
    a_lines = [line for line in p_lines["lines"] if line["warehouse_code"] == "A"]
    assert len(a_lines) == 1
    assert a_lines[0]["quantity"] == 4
    assert a_lines[0]["tag_codes"] == ["MAT-REPORT-A", "MAT-REPORT-A-ALT"]


def test_deactivation_pushes_quantity_to_pending_and_keeps_old_version(
    db: sqlite3.Connection,
) -> None:
    first = svc.publish_park_report(
        db,
        "P",
        batch_codes=PARK_BATCH,
        received_from=WINDOW[0],
        received_to=WINDOW[1],
    )
    svc.deactivate_warehouse(db, "P", "B", at="2026-12-11T09:00:00.000000Z")
    second = svc.publish_park_report(
        db,
        "P",
        batch_codes=PARK_BATCH,
        received_from=WINDOW[0],
        received_to=WINDOW[1],
    )

    assert second["warehouse_totals"] == {"A": 4}
    assert second["pending_quantity"] == 8
    assert second["pending_sources"] == {"B": 8}
    assert second["total_quantity"] == 12

    old = svc.get_version(db, first["version_id"])
    assert old["warehouse_totals"] == {"A": 4, "B": 8}
    assert any(m["warehouse_code"] == "B" and m["active"] for m in old["roster"])
    assert any(m["warehouse_code"] == "B" and not m["active"] for m in second["roster"])


def test_clarification_updates_only_q_once(db: sqlite3.Connection) -> None:
    _orig_p(db)
    q = svc.publish_park_report(db, "Q", batch_codes=Q_BATCH)
    svc.publish_unattributed_report(db, batch_codes=U_BATCH)
    p_version_count = len(svc.list_versions(db, scope_key="P"))

    result = svc.clarify_receipt(
        db,
        _pending_id(db),
        "Q",
        "C",
        applied_by="shift-lead",
        note="confirmed Q/C",
        at="2026-12-11T09:03:00.000000Z",
    )
    current_q = svc.current_report(db, "Q")
    old_q = svc.get_version(db, q["version_id"])

    assert current_q["warehouse_totals"] == {"C": 12}
    assert old_q["warehouse_totals"] == {"C": 7}
    assert result["applied_version"]["version_id"] == current_q["version_id"]
    assert len(svc.list_versions(db, scope_key="P")) == p_version_count

    with pytest.raises(svc.AlreadyClarified):
        svc.clarify_receipt(db, _pending_id(db), "Q", "C", applied_by="again")
    assert len(svc.list_versions(db, scope_key="Q")) == 2

    assert svc.current_report(db, svc.UNATTRIBUTED)["status"] == "resolved"
    old_u = svc.list_versions(db, scope_key=svc.UNATTRIBUTED)
    assert len(old_u) == 1 and old_u[0]["total_quantity"] == 5


def test_pagination_is_pinned_to_old_version(db: sqlite3.Connection) -> None:
    first = _orig_p(db)
    page = svc.current_report(db, "P", limit=1)
    assert page["has_more"] is True
    assert page["next_cursor"] is not None

    svc.deactivate_warehouse(db, "P", "B")
    svc.publish_park_report(
        db,
        "P",
        batch_codes=PARK_BATCH,
        received_from=WINDOW[0],
        received_to=WINDOW[1],
    )

    rest = svc.query_version(db, first["version_id"], after=page["next_cursor"], limit=10)
    assert rest["has_more"] is False
    assert [line["warehouse_code"] for line in rest["lines"]] == ["B"]
    assert rest["warehouse_totals"] == {"A": 4, "B": 8}

    fresh = svc.current_report(db, "P")
    assert fresh["warehouse_totals"] == {"A": 4}
    assert fresh["pending_quantity"] == 8


def test_abort_after_subtotal_is_invisible_and_recoverable(db: sqlite3.Connection) -> None:
    good = _orig_p(db)
    with pytest.raises(svc.ReportAborted):
        svc.publish_park_report(
            db,
            "P",
            batch_codes=PARK_BATCH,
            received_from=WINDOW[0],
            received_to=WINDOW[1],
            fault_after_subtotal=True,
        )
    assert svc.current_report(db, "P")["version_id"] == good["version_id"]
    drafts = db.execute(
        "SELECT COUNT(*) AS n FROM report_version WHERE status = 'draft'"
    ).fetchone()["n"]
    assert drafts == 1

    recovered = svc.recover_incomplete(db)
    assert recovered["removed"] == 1
    assert svc.current_report(db, "P")["version_id"] == good["version_id"]


def test_abort_before_publish_leaves_no_partial_lines(db: sqlite3.Connection) -> None:
    good = _orig_p(db)
    with pytest.raises(svc.ReportAborted):
        svc.publish_park_report(
            db,
            "P",
            batch_codes=PARK_BATCH,
            received_from=WINDOW[0],
            received_to=WINDOW[1],
            fault_before_publish=True,
        )
    assert svc.current_report(db, "P")["version_id"] == good["version_id"]
    draft_ids = [
        row["id"]
        for row in db.execute("SELECT id FROM report_version WHERE status = 'draft'").fetchall()
    ]
    assert draft_ids, "staged draft should exist for recovery"
    assert svc.recover_incomplete(db)["removed"] == len(draft_ids)
    assert db.execute("SELECT COUNT(*) AS n FROM report_line").fetchone()["n"] == 2


def test_scoped_read_does_not_materialize_unrelated_rows(tmp_path: Path) -> None:
    conn = svc.setup_demo_database(tmp_path / "big.sqlite", unrelated=200_000)
    try:
        meter = svc.ReadMeter()
        version = svc.publish_park_report(
            conn,
            "P",
            batch_codes=PARK_BATCH,
            received_from=WINDOW[0],
            received_to=WINDOW[1],
            meter=meter,
        )
        assert version["total_quantity"] == 12
        assert meter.source_rows == 2
        assert set(meter.source_receipt_ids) == {1, 2}
        assert svc.count_scoped_source_rows(conn, park_code="P", batch_codes=PARK_BATCH) == 2
        assert svc.scoped_read_is_indexed(conn, park_code="P", batch_codes=PARK_BATCH)
        total = conn.execute("SELECT COUNT(*) AS n FROM receipt_line").fetchone()["n"]
        assert total == 200_004
    finally:
        conn.close()


def test_emissions_audit_both_versions(db: sqlite3.Connection) -> None:
    first = _orig_p(db)
    second = svc.publish_park_report(
        db,
        "P",
        batch_codes=PARK_BATCH,
        received_from=WINDOW[0],
        received_to=WINDOW[1],
    )
    svc.record_emission(
        db,
        first["version_id"],
        issued_by="night-shift",
        at="2026-12-10T08:10:00.000000Z",
    )
    svc.record_emission(
        db,
        second["version_id"],
        issued_by="night-shift",
        at="2026-12-11T09:10:00.000000Z",
    )
    emissions = svc.list_emissions(db, scope_key="P")
    assert [item["version_number"] for item in emissions] == [1, 2]
    assert emissions[0]["issued_at"] < emissions[1]["issued_at"]
    assert emissions[0]["query_scope"]["batch_codes"] == ["P-001"]


def test_concurrent_clarification_produces_one_version(tmp_path: Path) -> None:
    path = tmp_path / "concurrent.sqlite"
    conn = svc.setup_demo_database(path, unrelated=0)
    svc.publish_park_report(conn, "Q", batch_codes=Q_BATCH)
    svc.publish_unattributed_report(conn, batch_codes=U_BATCH)
    receipt_id = _pending_id(conn)
    conn.close()

    successes: list[dict] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def attempt(name: str) -> None:
        local = svc.connect(path)
        try:
            barrier.wait(timeout=10)
            successes.append(
                svc.clarify_receipt(
                    local,
                    receipt_id,
                    "Q",
                    "C",
                    applied_by=name,
                )
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            local.close()

    threads = [threading.Thread(target=attempt, args=(f"worker-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check = svc.connect(path)
    try:
        assert len(successes) == 1
        assert len(errors) == 1
        assert isinstance(errors[0], svc.AlreadyClarified)
        assert len(svc.list_clarifications(check)) == 1
        assert len(svc.list_versions(check, scope_key="Q")) == 2
        assert svc.current_report(check, "Q")["warehouse_totals"] == {"C": 12}
    finally:
        check.close()


def test_verify_all_passes(db: sqlite3.Connection) -> None:
    first = _orig_p(db)
    svc.publish_park_report(db, "Q", batch_codes=Q_BATCH)
    svc.publish_unattributed_report(db, batch_codes=U_BATCH)
    svc.deactivate_warehouse(db, "P", "B")
    svc.publish_park_report(
        db,
        "P",
        batch_codes=PARK_BATCH,
        received_from=WINDOW[0],
        received_to=WINDOW[1],
    )
    svc.clarify_receipt(db, _pending_id(db), "Q", "C", applied_by="shift-lead")
    db.execute(
        "INSERT INTO report_emission (version_id, park_id, issued_at, issued_by, purpose, query_scope) "
        "VALUES (?, (SELECT id FROM park WHERE code='P'), ?, 'shift', 'daily-report', '{}')",
        (first["version_id"], "2026-12-10T08:10:00.000000Z"),
    )
    db.execute(
        "INSERT INTO report_emission (version_id, park_id, issued_at, issued_by, purpose, query_scope) "
        "VALUES (?, (SELECT id FROM park WHERE code='P'), ?, 'shift', 'daily-report', '{}')",
        (
            svc.current_report(db, "P")["version_id"],
            "2026-12-11T09:10:00.000000Z",
        ),
    )
    db.execute(
        "INSERT INTO report_emission (version_id, park_id, issued_at, issued_by, purpose, query_scope) "
        "VALUES (?, (SELECT id FROM park WHERE code='Q'), ?, 'shift', 'daily-report', '{}')",
        (svc.current_report(db, "Q")["version_id"], "2026-12-11T10:00:00.000000Z"),
    )
    db.commit()
    result = svc.verify_all(db)
    assert result["passed"], result
