"""Tests for the migration-coalescer verification toolkit.

The tests are plain pytest-style classes.  In the repository's full pytest
stack, ``tests/conftest.py`` bootstraps the SQLAlchemy testing plugin, whose
collection hook only accepts subclasses of ``sqlalchemy.testing.fixtures.
TestBase`` (Alembic's own tests use that base); the supported runner for this
self-contained suite is therefore the built-in standalone runner, which needs
no pytest and works in the pinned ``.venv``::

    .venv/bin/python tests/test_sqlite_coalescer.py

They are also collected by plain pytest without the repository conftest::

    python -m pytest --noconftest tests/test_sqlite_coalescer.py

Every end-to-end test drives real Alembic script runs, SQLite readback and
independent-connection probes; no mock of the migration engine is used.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from migration_coalescer.benchmark import run_write_benchmark  # noqa: E402
from migration_coalescer.coalesce import decide_boundary  # noqa: E402
from migration_coalescer.contracts import ProbeSpec  # noqa: E402
from migration_coalescer.contracts import build_scenario  # noqa: E402
from migration_coalescer.observe import capture_snapshot  # noqa: E402
from migration_coalescer.observe import normalize_default  # noqa: E402
from migration_coalescer.render import render_history  # noqa: E402
from migration_coalescer.runner import seed_database  # noqa: E402
from migration_coalescer.runner import upgrade_inproc  # noqa: E402
from migration_coalescer.verify import run_verification  # noqa: E402


def _temp_dir(prefix: str) -> Path:
    # The execution sandbox only permits writes inside the workspace.
    root = REPO_ROOT / ".coalesce_unittest_tmp"
    root.mkdir(exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(root)))


class TestNormalization:
    def test_default_spelling_equivalent(self):
        assert normalize_default("''") == normalize_default("('')")
        assert (
            normalize_default("CURRENT_TIMESTAMP")
            == normalize_default("(current_timestamp)")
        )
        assert normalize_default(None) is None
        assert normalize_default("'new'") == "'new'"


class TestProbeAndSnapshot:
    def test_check_transition_detected_by_independent_probe(self):
        import sqlite3

        work = _temp_dir("probe-")
        try:
            db = work / "probe.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE events ("
                "id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new', "
                "CHECK (status IN ('new', 'active')))"
            )
            conn.execute("INSERT INTO events (id, status) VALUES (1, 'new')")
            conn.commit()
            conn.close()

            old_snap = capture_snapshot(
                db,
                "events",
                probes=(
                    ProbeSpec(
                        name="archived",
                        sql="INSERT INTO events (id, status) VALUES (9, 'archived')",
                        expect="fail",
                        fail_regex=r"CHECK constraint failed",
                    ),
                ),
            )
            assert old_snap.probes["archived"].outcome == "fail"
            assert old_snap.probe_rollback_ok is True
            assert old_snap.row_count == 1

            conn = sqlite3.connect(db)
            conn.execute("ALTER TABLE events RENAME TO events_old")
            conn.execute(
                "CREATE TABLE events ("
                "id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new', "
                "CHECK (status IN ('new', 'active', 'archived')))"
            )
            conn.execute(
                "INSERT INTO events (id, status) SELECT id, status FROM events_old"
            )
            conn.execute("DROP TABLE events_old")
            conn.commit()
            conn.close()

            new_snap = capture_snapshot(
                db,
                "events",
                probes=(
                    ProbeSpec(
                        name="archived",
                        sql="INSERT INTO events (id, status) VALUES (9, 'archived')",
                        read_sql="SELECT status FROM events WHERE id = 9",
                        expect="ok",
                    ),
                ),
            )
            assert new_snap.probes["archived"].outcome == "ok"
            assert new_snap.probes["archived"].read_value == "archived"

            decision = decide_boundary(old_snap, new_snap, boundary="unit")
            assert decision.merge is False
            assert "write_probes" in decision.changed_dimensions
        finally:
            shutil.rmtree(work, ignore_errors=True)


class TestEndToEndVerification:
    def test_full_functional_suite_passes_small(self):
        work = _temp_dir("e2e-")
        try:
            report = run_verification(
                workdir=work / "run",
                report_path=work / "report.json",
                functional_rows=120,
                run_benchmark=False,
            )
            assert report.overall == "passed", json.dumps(
                report.to_dict(), indent=2, default=str
            )[:4000]
            by_case = {c.case: c for c in report.cases}
            assert "C1_safe_pair_single_copy_equivalence" in by_case
            assert "C2_observable_intermediate_preserved" in by_case
            assert "C3_failing_rebuild_rollback" in by_case
            assert "C4_restart_retry_reopen" in by_case
            for case in report.cases:
                failed = [c for c in case.checks if not c.ok]
                assert failed == [], f"{case.case}: {failed}"
            assert (work / "report.json").exists()
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_safe_benchmark_single_copy_ratio(self):
        work = _temp_dir("bench-")
        try:
            scenario = build_scenario("safe_type_default_pair")
            legacy = render_history(
                work / "legacy", scenario, work / "legacy.db", tag="utleg", groups=None
            )
            coalesced = render_history(
                work / "coalesced",
                scenario,
                work / "coalesced.db",
                tag="utcoa",
                groups=[[0, 1]],
            )
            result = run_write_benchmark(
                scenario, legacy, coalesced, workdir=work, rows=8_000, threshold=0.75
            )
            assert result.legacy_copies == 2
            assert result.coalesced_copies == 1
            assert result.write_ratio < 0.75
            assert result.threshold_met is True
            assert result.checksum_equal is True
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_diff_gate_keeps_split_and_probe_failure(self):
        work = _temp_dir("diff-")
        try:
            scenario = build_scenario("diff_check_domain_pair")
            db = work / "diff.db"
            layout = render_history(work / "history", scenario, db, tag="utdiff")
            art = work / "art"
            base = upgrade_inproc(
                layout.ini_path, "0001", artifacts_dir=art, name="base"
            )
            assert base.ok, base.error
            seed_database(db, scenario.seed, 120)
            snapshot_kwargs = dict(
                queries=scenario.queries,
                probes=scenario.probes,
                checksum_sql=scenario.checksum_sql,
            )
            s_base = capture_snapshot(db, scenario.table, **snapshot_kwargs)
            assert s_base.probes["archived_write"].outcome == "fail"

            r1 = upgrade_inproc(
                layout.ini_path,
                layout.group_revisions[0],
                artifacts_dir=art,
                name="s1",
            )
            assert r1.ok, r1.error
            s_after1 = capture_snapshot(db, scenario.table, **snapshot_kwargs)

            r2 = upgrade_inproc(
                layout.ini_path,
                layout.group_revisions[1],
                artifacts_dir=art,
                name="s2",
            )
            assert r2.ok, r2.error
            s_after2 = capture_snapshot(db, scenario.table, **snapshot_kwargs)

            decision = decide_boundary(s_after1, s_after2)
            assert decision.merge is False
            assert r1.copy_inserts == 1
            assert r2.copy_inserts == 1
            assert s_after1.probes["archived_write"].outcome == "fail"
            assert s_after2.probes["archived_write"].outcome == "ok"
            assert s_after2.probes["archived_write"].read_value == "archived"
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _run_standalone() -> int:
    classes = [
        value
        for name, value in sorted(globals().items())
        if isinstance(value, type) and name.startswith("Test")
    ]
    total = 0
    failures = 0
    for cls in classes:
        instance = cls()
        for method_name in sorted(
            name for name in dir(cls) if name.startswith("test_")
        ):
            total += 1
            try:
                getattr(instance, method_name)()
            except Exception:  # noqa: BLE001 - standalone runner reports all
                failures += 1
                print(f"FAIL {cls.__name__}.{method_name}")
                traceback.print_exc()
            else:
                print(f"ok {cls.__name__}.{method_name}")
    print(f"\nRan {total} tests; {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_run_standalone())
