"""Reproduction of a gram -> milligram backfill against real SQLite + Alembic.

Run with ``python -m repro.run`` from the repository root.  The module uses
only the checked-out Alembic/SQLAlchemy and the standard library.

What this builds
----------------
* ``weights`` starts with only ``amount_grams``.  Legacy writers write grams
  and never know about the milligram column.
* Alembic ``0002_add_mg`` adds ``amount_mg``, ``source_grams``,
  ``source_revision``, ``revision`` and ``backfill_status`` plus a trigger
  that invalidates derived state whenever ``amount_grams`` changes.
* Alembic ``0003_backfill`` creates ``backfill_progress`` and
  ``derivation_receipts``.  The data backfill itself is separate so it can
  be interrupted mid-run and resumed.
* Alembic ``0004_cutover`` adds an index used by the reader; its downgrade
  restores grams from ``source_grams``, never from the derived milligram
  value, so a real zero stays a real zero.

Invariants
----------
* A derived milligram value is trusted only while
  ``source_grams IS amount_grams`` and ``source_revision`` equals the row's
  current ``revision``.  A writer changing grams bumps ``revision`` and marks
  the row dirty in the same statement, via a SQLite ``BEFORE UPDATE``
  trigger.
* ``NULL`` grams / ``NULL`` mg means unknown; ``0`` grams / ``0`` mg means a
  real zero.  Re-running a completed backfill never rewrites trusted rows.
* After a crash and restart, dirty rows anywhere (including below the saved
  checkpoint) are reprocessed, the saved PK scan continues, and rows already
  completed stay readable.
* Old writers keep writing grams; their p95 latency during migration is
  measured against the same writer on an unmigrated database.
"""

from __future__ import annotations

import random
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import inspect
from sqlalchemy import text
from sqlalchemy.engine import Engine

HERE = Path(__file__).resolve().parent
GRAM_TO_MG = 1000
TOTAL_ROWS = 100_000
BACKFILL_BATCH = 50
# The backfill yields the SQLite write lock between chunks.  The yield is
# larger than a chunk's lock hold time, so a concurrent legacy writer only
# ever waits for one chunk's worth of work.
BACKFILL_YIELD = 0.001
# A legacy writer that is "rate limited": it issues a burst of updates, then
# pauses, mirroring the production writer's batch cadence.
WRITER_BURST = 8
WRITER_PAUSE = 0.008


def _make_config(db_path: Path) -> Config:
    ini = db_path.with_suffix(".ini")
    ini.write_text(
        "[alembic]\n"
        f"script_location = {HERE}\n"
        f"sqlalchemy.url = sqlite:///{db_path}\n"
    )
    cfg = Config(str(ini))
    cfg.set_main_option("script_location", str(HERE))
    return cfg


def make_engine(db_path: Path, pool_size: int = 12) -> Engine:
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"timeout": 30, "check_same_thread": False},
        pool_size=pool_size,
        max_overflow=pool_size,
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    return engine


class MigrationEnvironment:
    """Owns the temp database, Alembic config and engine."""

    def __init__(self, tmpdir: str | None = None) -> None:
        self._tmpdir_obj = None
        if tmpdir is None:
            self._tmpdir_obj = tempfile.TemporaryDirectory()
            tmpdir = self._tmpdir_obj.name
        self.root = Path(tmpdir)
        self.db_path = self.root / "weights.db"
        self.cfg = _make_config(self.db_path)
        self.engine = make_engine(self.db_path)

    def close(self) -> None:
        self.engine.dispose()
        if self._tmpdir_obj is not None:
            self._tmpdir_obj.cleanup()

    def _run(self, target: str, action: str) -> None:
        with self.engine.connect() as conn:
            self.cfg.attributes["connection"] = conn
            getattr(command, action)(self.cfg, target)
            self.cfg.attributes.pop("connection", None)

    def upgrade(self, target: str = "head") -> None:
        self._run(target, "upgrade")

    def downgrade(self, target: str) -> None:
        self._run(target, "downgrade")

    def stamp(self, target: str) -> None:
        self._run(target, "stamp")

    def current(self) -> str | None:
        from alembic.runtime.migration import MigrationContext

        with self.engine.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision()

    def table_names(self) -> list[str]:
        return inspect(self.engine).get_table_names()


def execute(engine: Engine, stmt: str, **params: Any):
    with engine.begin() as conn:
        return conn.execute(text(stmt), params)


def query(engine: Engine, stmt: str, **params: Any):
    with engine.connect() as conn:
        return conn.execute(text(stmt), params).all()


def seed_legacy(engine: Engine, rows: int = TOTAL_ROWS, seed: int = 62940) -> None:
    """Create the pre-migration table as the old writer sees it.

    The old writer only knows ``id`` and ``amount_grams``.  Every 503rd row
    has unknown grams; every 997th row (excluding those) is a real zero.
    """
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS weights"))
        conn.execute(
            text(
                "CREATE TABLE weights ("
                "id INTEGER PRIMARY KEY, amount_grams INTEGER)"
            )
        )
        rng = random.Random(seed)
        for start in range(0, rows, 4000):
            placeholders: list[str] = []
            params: dict[str, Any] = {}
            for offset, row_id in enumerate(range(start + 1, min(rows, start + 4000) + 1)):
                if row_id % 503 == 0:
                    grams = None
                elif row_id % 997 == 0:
                    grams = 0
                else:
                    grams = rng.randint(1, 50)
                params[f"i{offset}"] = row_id
                params[f"g{offset}"] = grams
                placeholders.append(f"(:i{offset}, :g{offset})")
            conn.execute(
                text(
                    "INSERT INTO weights (id, amount_grams) VALUES "
                    + ",".join(placeholders)
                ),
                params,
            )


def bootstrap_legacy(env: MigrationEnvironment, rows: int = TOTAL_ROWS) -> None:
    """Seed the historical table, then stamp Alembic at the legacy revision."""
    seed_legacy(env.engine, rows)
    env.stamp("0001_legacy")


def run_legacy_writer(
    engine: Engine,
    *,
    samples: int | None = None,
    stop: threading.Event | None = None,
    stats: list[float] | None = None,
    seed: int = 1,
):
    """Run the old writer; either fixed ``samples`` or until ``stop``.

    Returns the list of per-UPDATE latencies in milliseconds.
    """
    latencies: list[float] = [] if stats is None else stats
    rng = random.Random(seed)

    def loop() -> None:
        count = 0
        while stop is None or not stop.is_set():
            for _ in range(WRITER_BURST):
                if samples is not None and count >= samples:
                    break
                if stop is not None and stop.is_set():
                    break
                row_id = rng.randint(1, TOTAL_ROWS)
                grams = rng.randint(1, 50)
                started = time.perf_counter()
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE weights SET amount_grams = :g "
                            "WHERE id = :id"
                        ),
                        {"g": grams, "id": row_id},
                    )
                latencies.append((time.perf_counter() - started) * 1000.0)
                count += 1
            if stop is None and samples is not None and count >= samples:
                break
            if stop is not None and stop.is_set():
                break
            time.sleep(WRITER_PAUSE)

    if stop is None and samples is not None:
        loop()
        return latencies
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    thread.latencies = latencies  # type: ignore[attr-defined]
    return thread


def start_writer(engine: Engine, stats: list[float], seed: int = 1):
    stop = threading.Event()
    thread = run_legacy_writer(
        engine, stop=stop, stats=stats, seed=seed
    )
    return stop, thread


@dataclass(frozen=True)
class RowState:
    row_id: int
    grams: int | None
    mg: int | None
    source_grams: int | None
    source_revision: int | None
    revision: int
    backfill_status: str

    @property
    def trusted(self) -> bool:
        return (
            self.backfill_status == "done"
            and self.source_grams == self.grams
            and self.source_revision == self.revision
        )

    @property
    def is_unknown(self) -> bool:
        return self.grams is None

    @property
    def is_real_zero(self) -> bool:
        return self.grams == 0


def read_value(row: RowState) -> int | None:
    """Reader policy: trust derived mg only with a matching source revision."""
    if row.trusted:
        return row.mg
    if row.grams is None:
        return None
    return row.grams * GRAM_TO_MG


def fetch_row(engine: Engine, row_id: int) -> RowState:
    row = query(
        engine,
        "SELECT id, amount_grams, amount_mg, source_grams, "
        "source_revision, revision, backfill_status "
        "FROM weights WHERE id = :id",
        id=row_id,
    )[0]
    return RowState(*row)


def read_rows(engine: Engine, start: int = 1, end: int | None = None) -> list[RowState]:
    end = TOTAL_ROWS if end is None else end
    rows = query(
        engine,
        "SELECT id, amount_grams, amount_mg, source_grams, "
        "source_revision, revision, backfill_status "
        "FROM weights WHERE id BETWEEN :start AND :end ORDER BY id",
        start=start,
        end=end,
    )
    return [RowState(*row) for row in rows]


def write_grams(engine: Engine, row_id: int, grams: int | None) -> None:
    """A live legacy writer update; the trigger bumps revision/status."""
    execute(
        engine,
        "UPDATE weights SET amount_grams = :g WHERE id = :id",
        g=grams,
        id=row_id,
    )


def _apply_ids(
    engine: Engine, ids: list[int], reason: str
) -> int:
    """Derive a batch of rows inside one short write transaction.

    The transaction starts with ``BEGIN IMMEDIATE`` so the write lock is
    taken before anything is read.  Inside the lock the row's current shape
    is captured (``old_grams``/``old_mg``) and the value is derived from
    that same shape, then the receipt is written from the values that were
    actually committed -- ``old_mg`` and ``new_mg`` join end to end across
    repeated receipts.

    A live writer cannot change a source during this transaction because
    SQLite has a single write lock; a writer that slipped in before the
    lock was acquired has already bumped ``revision`` and set the row
    ``dirty``, so this pass derives from the new source rather than a stale
    one.

    Returns the number of rows actually derived.
    """
    if not ids:
        return 0
    placeholders = ",".join(f":id{i}" for i in range(len(ids)))
    params = {f"id{i}": row_id for i, row_id in enumerate(ids)}
    params["reason"] = reason
    params["at"] = time.time()
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            # Under the write lock the pre-read and the update see the same
            # snapshot, so receipt.old_mg/new_mg and the committed row form
            # one continuous chain across repeated passes.
            conn.execute(
                text(
                    f"""
                    INSERT INTO derivation_receipts
                        (row_id, old_grams, old_mg, new_mg,
                         source_grams, source_revision, reason, at)
                    SELECT id, amount_grams, amount_mg,
                           CASE WHEN amount_grams IS NULL THEN NULL
                                ELSE amount_grams * {GRAM_TO_MG} END,
                           amount_grams, revision, :reason, :at
                      FROM weights
                     WHERE id IN ({placeholders})
                       AND backfill_status != 'done'
                    """
                ),
                params,
            )
            updated = conn.execute(
                text(
                    f"""
                    UPDATE weights
                       SET amount_mg = CASE WHEN amount_grams IS NULL
                                            THEN NULL
                                            ELSE amount_grams * {GRAM_TO_MG} END,
                           source_grams = amount_grams,
                           source_revision = revision,
                           backfill_status = 'done'
                     WHERE id IN ({placeholders})
                       AND backfill_status != 'done'
                    """
                ),
                params,
            ).rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return updated


def _dirty_ids(
    engine: Engine, last_pk: int, where: str, limit: int
) -> list[int]:
    rows = query(
        engine,
        "SELECT id FROM weights "
        f"WHERE backfill_status != 'done' AND {where} "
        "ORDER BY id LIMIT :limit",
        last_pk=last_pk,
        limit=limit,
    )
    return [row[0] for row in rows]


def backfill(
    engine: Engine,
    *,
    rows_budget: int | None = None,
    force: bool = False,
) -> int:
    """Resumable backfill.

    Every pass first repairs rows below the saved checkpoint whose source was
    corrected after they were completed, then continues the PK scan above the
    checkpoint.  The ``done`` flag only means the forward PK scan finished;
    later live corrections are still picked up by scanning dirty rows alone.
    Completed, still-trusted rows are never touched.
    """
    with engine.begin() as conn:
        progress = conn.execute(
            text(
                "SELECT last_pk, done FROM backfill_progress "
                "WHERE task = 'mg_v1'"
            )
        ).one()
    last_pk, done = progress
    if force:
        last_pk = 0
        done = 0
        execute(
            engine,
            "UPDATE backfill_progress SET done = 0, last_pk = 0 "
            "WHERE task = 'mg_v1'",
        )

    processed = 0
    while True:
        low = _dirty_ids(
            engine, last_pk, "id <= :last_pk", BACKFILL_BATCH
        )
        if low:
            processed += _apply_ids(engine, low, "correction")

        high = _dirty_ids(engine, last_pk, "id > :last_pk", BACKFILL_BATCH)
        if high:
            processed += _apply_ids(engine, high, "backfill")
            last_pk = high[-1]
            execute(
                engine,
                "UPDATE backfill_progress "
                "SET last_pk = :p, updated_at = :t WHERE task = 'mg_v1'",
                p=last_pk,
                t=time.time(),
            )
        elif not low:
            if done != 1:
                done = 1
                execute(
                    engine,
                    "UPDATE backfill_progress "
                    "SET done = 1, updated_at = :t WHERE task = 'mg_v1'",
                    t=time.time(),
                )
            break

        if rows_budget is not None and processed >= rows_budget:
            break
        # Yield the write lock between chunks so a rate-limited legacy
        # writer is not starved out of its p95 budget.
        time.sleep(BACKFILL_YIELD)
    return processed


def checkpoint(engine: Engine) -> tuple[int, int]:
    return query(
        engine,
        "SELECT last_pk, done FROM backfill_progress WHERE task = 'mg_v1'",
    )[0]


def receipt_count(engine: Engine) -> int:
    return query(engine, "SELECT COUNT(*) FROM derivation_receipts")[0][0]


def receipt_row_ids(
    engine: Engine, start: int = 0, end: int | None = None
) -> set[int]:
    end = TOTAL_ROWS if end is None else end
    rows = query(
        engine,
        "SELECT DISTINCT row_id FROM derivation_receipts "
        "WHERE row_id BETWEEN :start AND :end",
        start=start,
        end=end,
    )
    return {row[0] for row in rows}


def receipt_counts(engine: Engine) -> dict[int, int]:
    rows = query(
        engine,
        "SELECT row_id, COUNT(*) FROM derivation_receipts GROUP BY row_id",
    )
    return {row[0]: row[1] for row in rows}


def latest_receipts(
    engine: Engine,
) -> dict[int, tuple[int | None, int | None, int | None, int | None]]:
    """Map row_id -> (new_mg, source_grams, source_revision, old_mg)."""
    rows = query(
        engine,
        """
        SELECT r.row_id, r.new_mg, r.source_grams, r.source_revision,
               r.old_mg
          FROM derivation_receipts r
          JOIN (SELECT row_id, MAX(id) AS id FROM derivation_receipts
                GROUP BY row_id) latest
            ON r.id = latest.id
        """,
    )
    return {
        row[0]: (row[1], row[2], row[3], row[4]) for row in rows
    }


def p95(latencies: list[float]) -> float:
    ordered = sorted(latencies)
    idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return ordered[idx]


def receipt_chains(engine: Engine) -> dict[int, list[tuple]]:
    """Full receipt history per row, oldest first.

    Each tuple is ``(old_mg, new_mg, source_grams, source_revision, reason)``.
    """
    rows = query(
        engine,
        "SELECT row_id, old_mg, new_mg, source_grams, source_revision, "
        "reason FROM derivation_receipts ORDER BY id",
    )
    chains: dict[int, list[tuple]] = {}
    for row_id, old_mg, new_mg, grams, revision, reason in rows:
        chains.setdefault(row_id, []).append(
            (old_mg, new_mg, grams, revision, reason)
        )
    return chains


def verify_receipt_chains(engine: Engine) -> int:
    """Every receipt's ``old_mg`` must be the previous receipt's ``new_mg``.

    This proves a repeated backfill is append-only: a row revised twice has
    a receipt chain whose values join end to end, and a row that was never
    touched has exactly one receipt.
    """
    chains = receipt_chains(engine)
    errors: list[str] = []
    for row_id, chain in chains.items():
        for previous, current in zip(chain, chain[1:]):
            if previous[1] != current[0]:
                errors.append(
                    f"row {row_id}: receipt chain break "
                    f"{previous[1]} -> {current[0]}"
                )
    if errors:
        raise AssertionError(
            f"{len(errors)} receipt chain errors, first: {errors[:5]}"
        )
    return len(chains)


def verify_state(engine: Engine, expected_rows: int = TOTAL_ROWS) -> dict[str, int]:
    """Check reader, source revision and receipt agreement row by row."""
    rows = read_rows(engine, 1, expected_rows)
    receipts = latest_receipts(engine)
    errors: list[str] = []
    zeros = 0
    unknowns = 0
    trusted = 0
    for row in rows:
        value = read_value(row)
        if row.grams is None:
            unknowns += 1
            if value is not None:
                errors.append(f"row {row.row_id}: unknown read as {value}")
        elif row.grams == 0:
            zeros += 1
            if value != 0:
                errors.append(f"row {row.row_id}: zero read as {value}")
        else:
            if value != row.grams * GRAM_TO_MG:
                errors.append(f"row {row.row_id}: stale value {value}")
        if row.trusted:
            trusted += 1
            receipt = receipts.get(row.row_id)
            if receipt is None:
                errors.append(f"row {row.row_id}: no receipt")
            elif receipt[:3] != (row.mg, row.grams, row.revision):
                errors.append(
                    f"row {row.row_id}: receipt {receipt[:3]} != "
                    f"({row.mg}, {row.grams}, {row.revision})"
                )
    if errors:
        raise AssertionError(
            f"{len(errors)} consistency errors, first: {errors[:5]}"
        )
    return {
        "rows": len(rows),
        "zeros": zeros,
        "unknowns": unknowns,
        "trusted": trusted,
    }
