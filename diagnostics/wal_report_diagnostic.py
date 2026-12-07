"""
WAL offline-report build diagnostic.

Simulates the Peewee offline-report build flow on real SQLite connections:

  phase A  open write txn, create the target staging table(s)
  phase B  load data in several batches
  phase C  flip the publish marker

Three failure/visibility shapes are reproduced against a local WAL database
that already has a published v1, using TWO independent SQLite connections
(two separate SqliteDatabase handles to the same file):

  S1  reader holds an old snapshot while writer commits v2, then ends txn
  S2  reader queries while the writer transaction is still open (uncommitted)
  S3  empty staging table is committed first, then batch 2 of the load
      violates a constraint and the whole load txn is rolled back

A final subprocess probe reopens every database from a brand new process to
show which build phases survived and whether the build can be resumed.

Run:
    .venv/bin/python diagnostics/wal_report_diagnostic.py
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import peewee
from peewee import (
    CharField,
    IntegerField,
    Model,
    SqliteDatabase,
)

OUT_DIR = Path(__file__).resolve().parent / "out"


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #
def make_models(database: SqliteDatabase):
    """Build a fresh set of model classes bound to one connection."""

    class ReportVersion(Model):
        version = IntegerField(primary_key=True)
        status = CharField()  # staging | published
        data_table = CharField()

        class Meta:
            table_name = "report_versions"

    class BuildPhase(Model):
        version = IntegerField()
        phase = CharField()  # staging_ddl | data_load | publish
        status = CharField()  # committed | failed
        detail = CharField(null=True)

        class Meta:
            table_name = "build_phases"

    def data_model(version: int):
        class ReportData(Model):
            id = IntegerField(primary_key=True)
            payload = CharField()

            class Meta:
                table_name = f"data_v{version}"

        ReportData.bind(database)
        return ReportData

    ReportVersion.bind(database)
    BuildPhase.bind(database)
    return ReportVersion, BuildPhase, data_model


# --------------------------------------------------------------------------- #
# Evidence recorder
# --------------------------------------------------------------------------- #
class Recorder:
    def __init__(self, name: str, db_path: Path):
        self.path = OUT_DIR / f"{name}.jsonl"
        self.db_path = db_path
        self.seq = 0
        self.path.write_text("")

    def log(self, actor: str, action: str, **evidence):
        self.seq += 1
        entry = {
            "seq": self.seq,
            "actor": actor,
            "action": action,
            "evidence": evidence,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        detail = " ".join(f"{k}={v}" for k, v in evidence.items())
        print(f"  [{self.seq:02d}] {actor:7s} {action:28s} {detail}")
        return entry


# --------------------------------------------------------------------------- #
# Connection-level probes (raw SQL so we see exactly what one connection sees)
# --------------------------------------------------------------------------- #
def list_user_tables(db: SqliteDatabase) -> list[str]:
    rows = db.execute_sql(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [name for name, in rows]


def table_exists(db: SqliteDatabase, table: str) -> bool:
    row = db.execute_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def count_rows(db: SqliteDatabase, table: str):
    if not table_exists(db, table):
        return None
    return db.execute_sql(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]


def published_version(db: SqliteDatabase):
    if not table_exists(db, "report_versions"):
        return None
    row = db.execute_sql(
        "SELECT version FROM report_versions WHERE status='published' "
        "ORDER BY version DESC LIMIT 1"
    ).fetchone()
    return None if row is None else row[0]


def version_rows(db: SqliteDatabase):
    if not table_exists(db, "report_versions"):
        return []
    return [
        {"version": v, "status": s, "data_table": t}
        for v, s, t in db.execute_sql(
            "SELECT version, status, data_table FROM report_versions ORDER BY version"
        ).fetchall()
    ]


def phase_rows(db: SqliteDatabase):
    if not table_exists(db, "build_phases"):
        return []
    return [
        {"version": v, "phase": p, "status": s, "detail": d}
        for v, p, s, d in db.execute_sql(
            "SELECT version, phase, status, detail FROM build_phases "
            "ORDER BY version, phase"
        ).fetchall()
    ]


def txn_state(db: SqliteDatabase) -> bool:
    """True while this connection has an open read/write transaction."""
    return bool(db.connection().in_transaction)


def journal_mode(db: SqliteDatabase) -> str:
    return db.execute_sql("PRAGMA journal_mode").fetchone()[0].lower()


def snapshot(rec: Recorder, actor: str, db: SqliteDatabase, label: str):
    """What a connection would serve to an external client right now."""
    tables = list_user_tables(db)
    published = published_version(db)
    counts = {
        table: count_rows(db, table)
        for table in tables
        if table.startswith("data_v")
    }
    info = {
        "label": label,
        "txn_open": bool(txn_state(db)),
        "journal_mode": journal_mode(db),
        "published_version": published,
        "served_version": published,
        "tables": tables,
        "data_row_counts": counts,
        "version_rows": version_rows(db),
        "build_phases": phase_rows(db),
    }
    rec.log(actor, "external_snapshot", **info)
    return info


def open_connection(role: str, path: Path) -> SqliteDatabase:
    db = SqliteDatabase(
        str(path),
        pragmas={
            "journal_mode": "wal",
            "foreign_keys": 1,
            "synchronous": "NORMAL",
        },
        timeout=30,
    )
    db.connect()
    assert journal_mode(db) == "wal", f"{role} did not get WAL"
    return db


# --------------------------------------------------------------------------- #
# Shared build steps (mirrors the Peewee batch_commit build flow)
# --------------------------------------------------------------------------- #
def seed_published_v1(path: Path, rec: Recorder):
    """Create a WAL database whose current completed release is v1."""
    writer = open_connection("writer", path)
    ReportVersion, BuildPhase, data_model = make_models(writer)
    writer.create_tables([ReportVersion, BuildPhase])
    data_v1 = data_model(1)
    writer.create_tables([data_v1])

    ReportVersion.create(version=1, status="published", data_table="data_v1")
    for i in range(1, 4):
        data_v1.create(id=i, payload=f"v1-row-{i}")
    BuildPhase.create(version=1, phase="staging_ddl", status="committed")
    BuildPhase.create(version=1, phase="data_load", status="committed")
    BuildPhase.create(version=1, phase="publish", status="committed")
    if txn_state(writer):
        writer.commit()
    rec.log(
        "writer",
        "seed_v1",
        tables=list_user_tables(writer),
        published=published_version(writer),
        data_v1_rows=count_rows(writer, "data_v1"),
    )
    writer.close()


def print_wal_files(path: Path, rec: Recorder, actor: str, label: str):
    siblings = {
        suffix: (path.parent / (path.name + suffix)).exists()
        for suffix in ("", "-wal", "-shm")
    }
    rec.log(actor, label, wal_files=siblings)


# --------------------------------------------------------------------------- #
# Scenario 1: old reader snapshot vs committed v2
# --------------------------------------------------------------------------- #
def scenario_snapshot(path: Path):
    print("\n=== S1 reader holds old snapshot; writer commits v2 ===")
    rec = Recorder("s1_snapshot", path)
    seed_published_v1(path, rec)

    reader = open_connection("reader", path)
    writer = open_connection("writer", path)
    r_ver, r_phase, r_data = make_models(reader)
    w_ver, w_phase, w_data = make_models(writer)

    print_wal_files(path, rec, "system", "wal_files_present")

    # Reader opens a transaction and reads v1. The first read fixes the WAL
    # snapshot this transaction will keep using.
    rec.log("reader", "BEGIN")
    reader.begin()
    snap_r1 = snapshot(rec, "reader", reader, "inside_reader_txn_before_v2")
    assert snap_r1["served_version"] == 1

    # Writer builds v2 end to end in one write transaction, then commits.
    rec.log("writer", "BEGIN")
    writer.begin()
    data_v2 = w_data(2)
    writer.create_tables([data_v2])
    for i in range(1, 5):
        data_v2.create(id=i, payload=f"v2-row-{i}")
    w_ver.create(version=2, status="staging", data_table="data_v2")
    w_phase.create(version=2, phase="staging_ddl", status="committed")
    w_phase.create(version=2, phase="data_load", status="committed")
    snapshot(rec, "writer", writer, "inside_writer_txn_v2_visible_to_self")
    rec.log(
        "writer",
        "COMMIT",
        data_v2_rows=count_rows(writer, "data_v2"),
        marker_rows_before_publish=version_rows(writer),
    )
    writer.commit()

    # Flip publish marker in its own short committed transaction.
    writer.begin()
    writer.execute_sql(
        "UPDATE report_versions SET status='published' WHERE version=2"
    )
    w_phase.create(version=2, phase="publish", status="committed")
    writer.commit()
    rec.log(
        "writer",
        "publish_v2_committed",
        published=published_version(writer),
        data_v2_rows=count_rows(writer, "data_v2"),
    )

    # Reader re-queries WITHOUT leaving its original transaction.
    snap_r2 = snapshot(rec, "reader", reader, "same_reader_txn_after_writer_commit")
    rec.log(
        "reader",
        "requery_inside_old_txn",
        still_serves=snap_r2["served_version"],
        sees_data_v2="data_v2" in snap_r2["tables"],
    )

    # Reader ends the transaction and starts a fresh one.
    rec.log("reader", "COMMIT (end old snapshot txn)")
    reader.commit()
    reader.begin()
    snap_r3 = snapshot(rec, "reader", reader, "fresh_reader_txn_after_commit")
    rec.log(
        "reader",
        "requery_new_txn",
        now_serves=snap_r3["served_version"],
        sees_data_v2="data_v2" in snap_r3["tables"],
        data_v2_rows=snap_r3["data_row_counts"].get("data_v2"),
    )
    reader.commit()

    reader.close()
    writer.close()
    return rec


# --------------------------------------------------------------------------- #
# Scenario 2: writer has not committed yet
# --------------------------------------------------------------------------- #
def scenario_uncommitted(path: Path):
    print("\n=== S2 reader queries while writer txn is still open ===")
    rec = Recorder("s2_uncommitted", path)
    seed_published_v1(path, rec)

    reader = open_connection("reader", path)
    writer = open_connection("writer", path)
    w_ver, w_phase, w_data = make_models(writer)

    # Each reader query is its OWN newly opened transaction, so any v1 result
    # cannot be blamed on a stale reader snapshot.
    def fresh_reader_read(label: str):
        rec.log("reader", "BEGIN (brand new read txn)")
        reader.begin()
        snap = snapshot(rec, "reader", reader, label)
        reader.commit()
        rec.log("reader", "COMMIT")
        return snap

    before = fresh_reader_read("before_writer_starts")
    assert before["served_version"] == 1

    rec.log("writer", "BEGIN (v2 build, left open)")
    writer.begin()
    data_v2 = w_data(2)
    writer.create_tables([data_v2])
    for i in range(1, 3):
        data_v2.create(id=i, payload=f"v2-row-{i}")
    w_ver.create(version=2, status="staging", data_table="data_v2")
    snapshot(rec, "writer", writer, "writer_sees_own_uncommitted_v2")

    during = fresh_reader_read("while_writer_txn_open")
    rec.log(
        "reader",
        "cannot_see_uncommitted_writer",
        serves=during["served_version"],
        sees_data_v2="data_v2" in during["tables"],
        reader_txn_was_fresh=True,
    )

    rec.log("writer", "ROLLBACK (build abandoned, nothing committed)")
    writer.rollback()

    after = fresh_reader_read("after_writer_rollback")
    rec.log(
        "reader",
        "after_rollback",
        serves=after["served_version"],
        sees_data_v2="data_v2" in after["tables"],
        tables=after["tables"],
        build_phases=after["build_phases"],
    )

    reader.close()
    writer.close()
    return rec


# --------------------------------------------------------------------------- #
# Scenario 3: staging DDL committed, then load txn fails and rolls back
# --------------------------------------------------------------------------- #
def scenario_load_failed(path: Path):
    print("\n=== S3 staging committed, batch 2 violates constraint, rollback ===")
    rec = Recorder("s3_load_failed", path)
    seed_published_v1(path, rec)

    reader = open_connection("reader", path)
    writer = open_connection("writer", path)
    w_ver, w_phase, w_data = make_models(writer)

    # Phase A: create empty staging table in its own txn and COMMIT it.
    rec.log("writer", "BEGIN phase A staging DDL")
    writer.begin()
    data_v2 = w_data(2)
    writer.create_tables([data_v2])
    w_phase.create(version=2, phase="staging_ddl", status="committed")
    writer.commit()
    rec.log(
        "writer",
        "COMMIT phase A",
        data_v2_exists=table_exists(writer, "data_v2"),
        data_v2_rows=count_rows(writer, "data_v2"),
    )

    # An independent reader already sees the committed (empty) target table.
    reader.begin()
    snap_staging = snapshot(rec, "reader", reader, "after_staging_ddl_committed")
    reader.commit()
    rec.log(
        "reader",
        "sees_committed_empty_staging",
        data_v2_exists="data_v2" in snap_staging["tables"],
        data_v2_rows=snap_staging["data_row_counts"].get("data_v2"),
        published=snap_staging["published_version"],
    )

    # Phase B: load in batches inside a new txn. Batch 2 breaks PK uniqueness.
    rec.log("writer", "BEGIN phase B data load")
    writer.begin()
    for i in range(1, 4):
        data_v2.create(id=i, payload=f"v2-batch1-{i}")
    w_phase.create(version=2, phase="data_load", status="committed",
                   detail="batch1")
    rec.log(
        "writer",
        "batch 1 inserted (not yet committed)",
        data_v2_rows_inside_txn=count_rows(writer, "data_v2"),
    )

    constraint_error = None
    try:
        data_v2.create(id=2, payload="v2-batch2-duplicate-id")
        data_v2.create(id=4, payload="v2-batch2-row")
    except (peewee.IntegrityError, sqlite3.IntegrityError) as exc:
        constraint_error = str(exc)
        rec.log("writer", "batch 2 IntegrityError", error=constraint_error)
        rec.log("writer", "ROLLBACK phase B")
        writer.rollback()

    # Writer state after rollback: table survives (committed DDL), rows do not.
    rec.log(
        "writer",
        "after_rollback",
        data_v2_exists=table_exists(writer, "data_v2"),
        data_v2_rows=count_rows(writer, "data_v2"),
        published=published_version(writer),
        build_phases=phase_rows(writer),
    )

    # Fresh independent reader confirms the same shape from another connection.
    reader.begin()
    snap_after = snapshot(rec, "reader", reader, "after_load_rollback_fresh_txn")
    reader.commit()
    rec.log(
        "reader",
        "confirmed_committed_table_empty_load",
        data_v2_exists="data_v2" in snap_after["tables"],
        data_v2_rows=snap_after["data_row_counts"].get("data_v2"),
        published=snap_after["published_version"],
        marker_rows=snap_after["version_rows"],
        build_phases=snap_after["build_phases"],
    )

    reader.close()
    writer.close()
    return rec, constraint_error


# --------------------------------------------------------------------------- #
# Process-reopen probe (runs as a separate OS process)
# --------------------------------------------------------------------------- #
def reopen_probe(db_path: str) -> dict:
    db = SqliteDatabase(
        db_path,
        pragmas={"journal_mode": "wal", "foreign_keys": 1},
        timeout=30,
    )
    db.connect()
    info = {
        "pid": os.getpid(),
        "journal_mode": journal_mode(db),
        "tables": list_user_tables(db),
        "published_version": published_version(db),
        "version_rows": version_rows(db),
        "build_phases": phase_rows(db),
        "data_row_counts": {
            table: count_rows(db, table)
            for table in list_user_tables(db)
            if table.startswith("data_v")
        },
    }
    db.close()
    return info


def reopen_in_new_process(path: Path, rec: Recorder):
    code = (
        "import json, sys; "
        "sys.path.insert(0, %r); "
        "from wal_report_diagnostic import reopen_probe; "
        "print(json.dumps(reopen_probe(%r), ensure_ascii=False))"
        % (str(Path(__file__).resolve().parent), str(path))
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(proc.stdout.strip())
    rec.log("new_process", "reopen_probe", parent_pid=os.getpid(), **info)
    return info


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for stale in OUT_DIR.glob("*.jsonl"):
        stale.unlink()

    s1_path = OUT_DIR / "s1.db"
    s2_path = OUT_DIR / "s2.db"
    s3_path = OUT_DIR / "s3.db"
    for path in (s1_path, s2_path, s3_path):
        for suffix in ("", "-wal", "-shm"):
            extra = path.parent / (path.name + suffix)
            if extra.exists():
                extra.unlink()

    rec_s1 = scenario_snapshot(s1_path)
    rec_s2 = scenario_uncommitted(s2_path)
    rec_s3, constraint_error = scenario_load_failed(s3_path)

    print("\n=== process reopen probes (brand new OS process per database) ===")
    reopen = {}
    for name, path, rec in (
        ("s1", s1_path, rec_s1),
        ("s2", s2_path, rec_s2),
        ("s3", s3_path, rec_s3),
    ):
        reopen[name] = reopen_in_new_process(path, rec)

    summary = {
        "sqlite_version": sqlite3.sqlite_version,
        "peewee_version": peewee.__version__,
        "scenarios": {
            "s1_snapshot_db": str(s1_path),
            "s2_uncommitted_db": str(s2_path),
            "s3_load_failed_db": str(s3_path),
        },
        "s3_constraint_error": constraint_error,
        "reopen": reopen,
    }
    (OUT_DIR / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nEvidence written under {OUT_DIR}")


if __name__ == "__main__":
    main()
