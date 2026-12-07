import json
import pathlib
import subprocess
import sys

import pytest

from sqlite_utils import Database

EXAMPLE_DIR = (
    pathlib.Path(__file__).parent.parent / "examples" / "day_end_reconciliation"
)
sys.path.insert(0, str(EXAMPLE_DIR))

import reconcile  # noqa: E402

BATCH = "2026-12-07-day-end"


@pytest.fixture
def partitions(tmpdir):
    """Two tiny WAL databases, each holding only its own partition."""
    paths = reconcile.partition_paths(pathlib.Path(tmpdir))
    opened = []
    for part, path in paths.items():
        db = reconcile.open_partition(path)
        reconcile.record_manifest(db, BATCH, part, 1)
        opened.append((reconcile.PartitionSpec(part, path, 1), db))
    yield opened
    for _spec, db in opened:
        db.close()


def test_each_partition_reports_from_its_own_rows(partitions):
    a_spec, a_db = partitions[0]
    b_spec, b_db = partitions[1]
    assert a_db.journal_mode == "wal"
    assert b_db.journal_mode == "wal"

    assert reconcile.report_partition(a_db, BATCH, "a") == reconcile.PartitionReport(
        name="a",
        expected_rows=1,
        actual_rows=0,
        status="pending",
        success_batch_id=None,
        imported_rows=0,
        detail="no completed success",
        actual_signature=reconcile.EMPTY_SIGNATURE,
    )
    assert reconcile.report_partition(b_db, BATCH, "b").status == "pending"


def test_partition_reports_loaded_from_actual_data(partitions):
    a_spec, a_db = partitions[0]
    rows = reconcile.rows_for_partition(BATCH, "a", a_spec.rows)
    reconcile.load_partition(a_db, BATCH, "a", rows)
    report = reconcile.report_partition(a_db, BATCH, "a")
    assert report.status == "loaded"
    assert report.actual_rows == 1
    assert report.success_batch_id == f"{BATCH}:a"
    assert reconcile.report_partition(partitions[1][1], BATCH, "b").status == "pending"


def test_delivery_blocks_until_every_expected_part_is_loaded(partitions):
    a_spec, a_db = partitions[0]
    b_spec, b_db = partitions[1]
    rows = reconcile.rows_for_partition(BATCH, "a", a_spec.rows)
    reconcile.load_partition(a_db, BATCH, "a", rows)

    summary = reconcile.delivery_summary(BATCH, partitions, ["a", "b"])
    assert summary["ready"] is False
    assert summary["blockers"] == ["b: pending (0/1)"]

    rows_b = reconcile.rows_for_partition(BATCH, "b", b_spec.rows)
    reconcile.load_partition(b_db, BATCH, "b", rows_b)
    summary = reconcile.delivery_summary(BATCH, partitions, ["a", "b"])
    assert summary["ready"] is True
    assert summary["blockers"] == []


def test_delivery_flags_missing_partition(partitions):
    summary = reconcile.delivery_summary(BATCH, partitions, ["a", "b", "c"])
    assert summary["ready"] is False
    assert "c: partition missing" in summary["blockers"]


def test_recovery_does_not_reuse_a_different_batch_success(partitions):
    a_spec, a_db = partitions[0]
    old_batch = "2026-12-06-day-end"
    rows = reconcile.rows_for_partition(old_batch, "a", a_spec.rows)
    reconcile.load_partition(a_db, old_batch, "a", rows)
    # The new batch has been declared but has no data and no success of its own.
    reconcile.record_manifest(a_db, BATCH, "a", a_spec.rows)

    report = reconcile.report_partition(a_db, BATCH, "a")
    assert report.status == "pending"
    assert report.success_batch_id is None
    assert reconcile.reusable_successes(BATCH, partitions) == {}


def test_recovery_does_not_reuse_a_success_when_ledger_disagrees_with_rows(
    partitions,
):
    a_spec, a_db = partitions[0]
    rows = reconcile.rows_for_partition(BATCH, "a", a_spec.rows + 1)
    reconcile.load_partition(a_db, BATCH, "a", rows)
    # A success was recorded for 2 rows, then an operator deleted one. The
    # ledger still says 2 imported but only 1 row survives.
    a_db.execute(
        "delete from daily_rows where batch_id = ? and part = ? and row_id = ?",
        [BATCH, "a", rows[-1]["row_id"]],
    )

    report = reconcile.report_partition(a_db, BATCH, "a")
    assert report.status == "partial"
    assert report.actual_rows == a_spec.rows
    assert report.expected_rows == a_spec.rows + 1
    assert report.imported_rows == a_spec.rows + 1
    assert report.success_batch_id is None
    assert reconcile.reusable_successes(BATCH, partitions) == {}
    assert reconcile.delivery_summary(BATCH, partitions, ["a"])["ready"] is False


def test_recovery_does_not_reuse_a_success_when_a_row_changed_in_place(partitions):
    a_spec, a_db = partitions[0]
    rows = reconcile.rows_for_partition(BATCH, "a", a_spec.rows)
    reconcile.load_partition(a_db, BATCH, "a", rows)
    # Same count, same keys, different payload: count-only checks would
    # happily reuse a success that no longer describes the actual batch.
    a_db.execute(
        "update daily_rows set amount_cents = amount_cents + 1 "
        "where batch_id = ? and part = ? and row_id = ?",
        [BATCH, "a", rows[0]["row_id"]],
    )

    report = reconcile.report_partition(a_db, BATCH, "a")
    assert report.actual_rows == a_spec.rows
    assert report.expected_rows == a_spec.rows
    # Correct count but wrong row content is not the batch we were assigned.
    assert report.status == "partial"
    assert report.success_batch_id is None
    assert reconcile.reusable_successes(BATCH, partitions) == {}
    assert reconcile.delivery_summary(BATCH, partitions, ["a"])["ready"] is False


def test_interrupted_child_leaves_only_first_partition_committed(tmpdir):
    workdir = pathlib.Path(tmpdir) / "day-end"
    views = pathlib.Path(tmpdir) / "views"
    result = subprocess.run(
        [
            sys.executable,
            str(EXAMPLE_DIR / "demo.py"),
            "--workdir",
            str(workdir),
            "--views",
            str(views),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    start = json.loads((views / "01-start.json").read_text())
    interrupted = json.loads((views / "02-interrupted.json").read_text())
    completed = json.loads((views / "03-completed.json").read_text())

    assert [p["status"] for p in start["parts"]] == ["pending", "pending"]
    assert start["delivery"]["ready"] is False
    assert start["delivery"]["blockers"] == ["a: pending (0/3)", "b: pending (0/2)"]

    assert [p["status"] for p in interrupted["parts"]] == ["loaded", "pending"]
    assert [p["actual_rows"] for p in interrupted["parts"]] == [3, 0]
    assert interrupted["delivery"]["ready"] is False
    assert interrupted["delivery"]["blockers"] == ["b: pending (0/2)"]

    assert [p["status"] for p in completed["parts"]] == ["loaded", "loaded"]
    assert [p["actual_rows"] for p in completed["parts"]] == [3, 2]
    assert completed["delivery"]["ready"] is True
    assert completed["delivery"]["blockers"] == []


def test_abort_saves_first_partition_and_resume_reuses_it(tmpdir):
    workdir = pathlib.Path(tmpdir) / "day-end"
    workdir.mkdir()

    demo = pytest.importorskip("demo")
    demo.prepare(workdir)
    abort = subprocess.run(
        [
            sys.executable,
            str(EXAMPLE_DIR / "demo.py"),
            "--child",
            "abort",
            "--workdir",
            str(workdir),
        ],
        check=False,
    )
    # The child exits at the interruption point after A committed in WAL.
    assert abort.returncode == 99

    partitions = demo.partitions_for(workdir)
    try:
        a_report = reconcile.report_partition(partitions[0][1], BATCH, "a")
        b_report = reconcile.report_partition(partitions[1][1], BATCH, "b")
        assert a_report.status == "loaded"
        assert a_report.success_batch_id == f"{BATCH}:a"
        assert b_report.status == "pending"
        assert reconcile.reusable_successes(BATCH, partitions) == {"a": f"{BATCH}:a"}

        # Recovery must reuse A's committed result instead of loading it again.
        resume = subprocess.run(
            [
                sys.executable,
                str(EXAMPLE_DIR / "demo.py"),
                "--child",
                "resume",
                "--workdir",
                str(workdir),
            ],
            check=False,
        )
        assert resume.returncode == 0

        a_after = reconcile.report_partition(partitions[0][1], BATCH, "a")
        b_after = reconcile.report_partition(partitions[1][1], BATCH, "b")
        assert a_after.actual_rows == 3
        assert a_after.success_batch_id == f"{BATCH}:a"
        assert b_after.status == "loaded"
        assert b_after.success_batch_id == f"{BATCH}:b"
        assert reconcile.delivery_summary(BATCH, partitions, ["a", "b"])[
            "ready"
        ] is True
    finally:
        for _spec, db in partitions:
            db.close()


def test_each_wal_partition_keeps_independent_write_modes(tmpdir):
    workdir = pathlib.Path(tmpdir) / "day-end"
    workdir.mkdir()
    demo = pytest.importorskip("demo")
    demo.prepare(workdir)
    partitions = demo.partitions_for(workdir)
    try:
        for spec, db in partitions:
            assert db.journal_mode == "wal"

        # A write committed to A is visible in A's WAL and absent from B.
        a_spec, a_db = partitions[0]
        reconcile.load_partition(
            a_db, BATCH, "a", reconcile.rows_for_partition(BATCH, "a", a_spec.rows)
        )
        b_spec, _b_db = partitions[1]
        other = Database(str(b_spec.path))
        try:
            assert other.execute(
                "select count(*) from daily_rows"
            ).fetchone()[0] == 0
        finally:
            other.close()
    finally:
        for _spec, db in partitions:
            db.close()
