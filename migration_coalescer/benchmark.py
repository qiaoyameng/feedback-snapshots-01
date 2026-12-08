"""Million-row disk-write economy benchmark.

Compares the generator's original two-copy history against the coalesced
one-copy history for a change that has no observable intermediate difference.

Measurement is performed at the SQLite page level: both benchmark runs use
WAL mode with auto-checkpoint disabled on the migration connection, so the
WAL file bytes captured by the generated ``env.py`` meter equal the page
frames SQLite appended to disk while executing the migration (one frame per
dirty page plus a 24-byte frame header).  Copy counts are independently
derived from the SQL trace.  The acceptance criterion is

    coalesced_wal_bytes / legacy_wal_bytes < 0.75

i.e. the single real copy writes less than three quarters of the two
consecutive copies.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import Scenario
from .render import HistoryLayout
from .runner import seed_database
from .runner import upgrade_inproc


@dataclass
class BenchmarkResult:
    rows: int
    legacy_copies: int
    coalesced_copies: int
    legacy_wal_bytes: int
    coalesced_wal_bytes: int
    write_ratio: float
    threshold: float
    threshold_met: bool
    legacy_frames: int | None
    coalesced_frames: int | None
    legacy_seconds: float
    coalesced_seconds: float
    checksum_legacy: list[Any] | None
    checksum_coalesced: list[Any] | None
    checksum_equal: bool
    legacy_trace: dict[str, int]
    coalesced_trace: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "legacy_copies": self.legacy_copies,
            "coalesced_copies": self.coalesced_copies,
            "legacy_wal_bytes": self.legacy_wal_bytes,
            "coalesced_wal_bytes": self.coalesced_wal_bytes,
            "write_ratio": round(self.write_ratio, 4),
            "threshold": self.threshold,
            "threshold_met": self.threshold_met,
            "legacy_wal_frames": self.legacy_frames,
            "coalesced_wal_frames": self.coalesced_frames,
            "legacy_seconds": round(self.legacy_seconds, 2),
            "coalesced_seconds": round(self.coalesced_seconds, 2),
            "checksum_legacy": self.checksum_legacy,
            "checksum_coalesced": self.checksum_coalesced,
            "checksum_equal": self.checksum_equal,
            "legacy_trace": self.legacy_trace,
            "coalesced_trace": self.coalesced_trace,
        }


def _checksum(db_path: Path, sql: str) -> list[Any] | None:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        return list(conn.execute(sql).fetchone())
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def run_write_benchmark(
    scenario: Scenario,
    legacy_layout: HistoryLayout,
    coalesced_layout: HistoryLayout,
    workdir: Path,
    rows: int = 1_000_000,
    *,
    threshold: float = 0.75,
) -> BenchmarkResult:
    """Seed ``rows`` into fresh legacy/coalesced DBs and run ``upgrade head``."""

    bench_dir = Path(workdir) / "benchmark"
    bench_dir.mkdir(parents=True, exist_ok=True)
    artifacts = bench_dir / "artifacts"

    legacy_db = bench_dir / f"{scenario.key}.legacy.{rows}.db"
    coalesced_db = bench_dir / f"{scenario.key}.coalesced.{rows}.db"
    for db in (legacy_db, coalesced_db):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db) + suffix)
            if p.exists():
                p.unlink()

    legacy_ini = legacy_layout.ini_for_db(legacy_db, "bench-legacy.ini")
    coalesced_ini = coalesced_layout.ini_for_db(
        coalesced_db, "bench-coalesced.ini"
    )

    # Baseline revision creates the starting schema via real Alembic.
    base_legacy = upgrade_inproc(
        legacy_ini,
        "0001",
        artifacts_dir=artifacts,
        name=f"bench-legacy-baseline-{rows}",
    )
    base_coalesced = upgrade_inproc(
        coalesced_ini,
        "0001",
        artifacts_dir=artifacts,
        name=f"bench-coalesced-baseline-{rows}",
    )
    if not base_legacy.ok or not base_coalesced.ok:
        raise RuntimeError(
            "benchmark baseline upgrade failed: "
            f"legacy={base_legacy.error} coalesced={base_coalesced.error}"
        )

    seed_database(legacy_db, scenario.seed, rows)
    seed_database(coalesced_db, scenario.seed, rows)

    legacy_run = upgrade_inproc(
        legacy_ini,
        legacy_layout.head_revision or "head",
        artifacts_dir=artifacts,
        name=f"bench-legacy-head-{rows}",
    )
    coalesced_run = upgrade_inproc(
        coalesced_ini,
        coalesced_layout.head_revision or "head",
        artifacts_dir=artifacts,
        name=f"bench-coalesced-head-{rows}",
    )
    if not legacy_run.ok:
        raise RuntimeError(f"benchmark legacy upgrade failed: {legacy_run.error}")
    if not coalesced_run.ok:
        raise RuntimeError(
            f"benchmark coalesced upgrade failed: {coalesced_run.error}"
        )

    legacy_meter = legacy_run.meter or {}
    coalesced_meter = coalesced_run.meter or {}
    legacy_wal = int(legacy_meter.get("wal_bytes", 0))
    coalesced_wal = int(coalesced_meter.get("wal_bytes", 0))
    ratio = coalesced_wal / legacy_wal if legacy_wal else float("inf")

    checksum_legacy = _checksum(legacy_db, scenario.checksum_sql)
    checksum_coalesced = _checksum(coalesced_db, scenario.checksum_sql)

    return BenchmarkResult(
        rows=rows,
        legacy_copies=legacy_run.copy_inserts,
        coalesced_copies=coalesced_run.copy_inserts,
        legacy_wal_bytes=legacy_wal,
        coalesced_wal_bytes=coalesced_wal,
        write_ratio=ratio,
        threshold=threshold,
        threshold_met=ratio < threshold
        and legacy_run.copy_inserts >= 2
        and coalesced_run.copy_inserts == 1,
        legacy_frames=legacy_meter.get("wal_frames_estimate"),
        coalesced_frames=coalesced_meter.get("wal_frames_estimate"),
        legacy_seconds=legacy_run.duration_s,
        coalesced_seconds=coalesced_run.duration_s,
        checksum_legacy=checksum_legacy,
        checksum_coalesced=checksum_coalesced,
        checksum_equal=checksum_legacy == checksum_coalesced,
        legacy_trace={
            "copy_inserts": legacy_run.copy_inserts,
            "tmp_creates": legacy_run.tmp_creates,
        },
        coalesced_trace={
            "copy_inserts": coalesced_run.copy_inserts,
            "tmp_creates": coalesced_run.tmp_creates,
        },
    )
