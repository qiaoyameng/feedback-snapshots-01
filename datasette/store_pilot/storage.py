"""SQLite storage, streaming ingestion and incremental update helpers."""

from __future__ import annotations

import csv
import datetime as _dt
import os
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass
from typing import Iterable, Iterator, Optional

from .schema import SCHEMA_SQL


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def connect_pilot_db(path: str | os.PathLike[str], *, readonly: bool = False) -> sqlite3.Connection:
    """Open a pilot database with row access and safe pragmas."""
    path_str = os.fspath(path)
    if readonly:
        quoted = urllib.parse.quote(os.path.abspath(path_str))
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(path_str)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_pilot_db(path: str | os.PathLike[str]) -> None:
    """Create the pilot schema (idempotent)."""
    conn = connect_pilot_db(path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


def detect_pilot_database(path: str | os.PathLike[str]) -> bool:
    """Return True when ``path`` looks like a store-pilot database."""
    if not os.path.exists(path):
        return False
    try:
        conn = connect_pilot_db(path, readonly=True)
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pilot_versions'"
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def iter_csv_observation_rows(fileobj) -> Iterator[tuple]:
    """Stream observation tuples from a CSV file object (bounded memory).

    Expected columns: window_id, district_id, pair_id, store_id,
    observed_at, passed (passed as 0/1/true/false/yes/no).
    """
    reader = csv.DictReader(fileobj)
    for raw in reader:
        passed_raw = str(raw.get("passed", "")).strip().lower()
        passed = 1 if passed_raw in ("1", "true", "yes", "y", "pass", "passed") else 0
        yield (
            raw["window_id"],
            raw["district_id"],
            raw["pair_id"],
            raw["store_id"],
            raw.get("observed_at") or None,
            passed,
        )


_INSERT_OBSERVATION_SQL = (
    "INSERT INTO pilot_observations "
    "(window_id, district_id, pair_id, store_id, observed_at, passed) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)


def insert_observation_rows(
    conn: sqlite3.Connection,
    rows: Iterable[tuple],
    *,
    batch_size: int = 4000,
) -> int:
    """Insert observation rows in chunks without materializing them all."""
    total = 0
    batch: list[tuple] = []
    for row in rows:
        batch.append(tuple(row))
        if len(batch) >= batch_size:
            conn.executemany(_INSERT_OBSERVATION_SQL, batch)
            total += len(batch)
            batch.clear()
    if batch:
        conn.executemany(_INSERT_OBSERVATION_SQL, batch)
        total += len(batch)
    return total


_REFRESH_AGG_SQL = """
INSERT INTO pilot_store_window_agg
    (window_id, store_id, district_id, pair_id, n_obs, n_passed, pass_rate, updated_at)
SELECT
    o.window_id,
    o.store_id,
    MAX(o.district_id),
    MAX(o.pair_id),
    COUNT(*),
    SUM(o.passed),
    CAST(SUM(o.passed) AS REAL) / COUNT(*),
    ?
FROM pilot_observations o
WHERE (? IS NULL OR o.district_id = ?)
  AND (? IS NULL OR o.window_id = ?)
GROUP BY o.window_id, o.store_id
ON CONFLICT (window_id, store_id) DO UPDATE SET
    district_id = excluded.district_id,
    pair_id = excluded.pair_id,
    n_obs = excluded.n_obs,
    n_passed = excluded.n_passed,
    pass_rate = excluded.pass_rate,
    updated_at = excluded.updated_at
"""


def refresh_store_aggregates(
    conn: sqlite3.Connection,
    *,
    district_id: Optional[str] = None,
    window_id: Optional[str] = None,
) -> int:
    """Recompute materialized store/window aggregates via SQL GROUP BY.

    Only the requested district/window scope is touched. Returns the number of
    aggregate rows upserted.
    """
    timestamp = utc_now_iso()
    cursor = conn.execute(
        _REFRESH_AGG_SQL,
        (timestamp, district_id, district_id, window_id, window_id),
    )
    return cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0


@dataclass
class UpdateReport:
    mode: str
    scope: str
    rows_written: int
    aggregates_refreshed: int
    elapsed_seconds: float
    affected_windows: list[str]

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "scope": self.scope,
            "rows_written": self.rows_written,
            "aggregates_refreshed": self.aggregates_refreshed,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "affected_windows": self.affected_windows,
        }


def _affected_windows(conn: sqlite3.Connection, district_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT window_id FROM pilot_observations WHERE district_id = ? ORDER BY window_id",
        (district_id,),
    ).fetchall()
    return [row[0] for row in rows]


def update_district(
    db_path: str | os.PathLike[str],
    district_id: str,
    observations: Optional[Iterable[tuple]] = None,
    *,
    window_id: Optional[str] = None,
    batch_size: int = 4000,
    refresh_aggregates: bool = True,
) -> UpdateReport:
    """Incrementally update one business district.

    When ``observations`` is supplied the district's existing observation rows
    (optionally limited to ``window_id``) are replaced by the streamed batch;
    otherwise only the district aggregates are recomputed. Only that district's
    aggregates are refreshed, so a 120k-row table with a single-district change
    never rescans or rewrites the other districts.
    """
    started = time.perf_counter()
    conn = connect_pilot_db(db_path)
    rows_written = 0
    agg_count = 0
    try:
        with conn:
            if observations is not None:
                if window_id is None:
                    conn.execute(
                        "DELETE FROM pilot_observations WHERE district_id = ?",
                        (district_id,),
                    )
                else:
                    conn.execute(
                        "DELETE FROM pilot_observations "
                        "WHERE district_id = ? AND window_id = ?",
                        (district_id, window_id),
                    )
                rows_written = insert_observation_rows(
                    conn, observations, batch_size=batch_size
                )
            if refresh_aggregates:
                agg_count = refresh_store_aggregates(
                    conn, district_id=district_id, window_id=window_id
                )
            affected = _affected_windows(conn, district_id)
        elapsed = time.perf_counter() - started
        return UpdateReport(
            mode="district_incremental",
            scope=district_id,
            rows_written=rows_written,
            aggregates_refreshed=agg_count,
            elapsed_seconds=elapsed,
            affected_windows=affected,
        )
    finally:
        conn.close()


def resend_all_observations(
    db_path: str | os.PathLike[str],
    observations: Iterable[tuple],
    *,
    batch_size: int = 4000,
) -> UpdateReport:
    """Full resend of every observation row (the same-tier baseline)."""
    started = time.perf_counter()
    conn = connect_pilot_db(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM pilot_observations")
            rows_written = insert_observation_rows(
                conn, observations, batch_size=batch_size
            )
            agg_count = refresh_store_aggregates(conn)
            windows = [
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT window_id FROM pilot_observations ORDER BY window_id"
                ).fetchall()
            ]
        elapsed = time.perf_counter() - started
        return UpdateReport(
            mode="full_resend",
            scope="all_districts",
            rows_written=rows_written,
            aggregates_refreshed=agg_count,
            elapsed_seconds=elapsed,
            affected_windows=windows,
        )
    finally:
        conn.close()


def persist_analysis(conn: sqlite3.Connection, result: dict) -> None:
    """Upsert a computed main result into the materialized result tables."""
    version_id = result["version"]["version_id"]
    window_id = result["window"]["window_id"]
    run_id = f"{version_id}@{window_id}"
    import json as _json

    conn.execute(
        """
        INSERT INTO pilot_analysis_runs
            (run_id, version_id, window_id, computed_at, pairs_total,
             pairs_participating, pairs_excluded, tickets_in_scope,
             observed_statistic, p_value_two_sided, allocation_count,
             extreme_allocation_count, legacy_independent_p, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id) DO UPDATE SET
            computed_at = excluded.computed_at,
            pairs_total = excluded.pairs_total,
            pairs_participating = excluded.pairs_participating,
            pairs_excluded = excluded.pairs_excluded,
            tickets_in_scope = excluded.tickets_in_scope,
            observed_statistic = excluded.observed_statistic,
            p_value_two_sided = excluded.p_value_two_sided,
            allocation_count = excluded.allocation_count,
            extreme_allocation_count = excluded.extreme_allocation_count,
            legacy_independent_p = excluded.legacy_independent_p,
            payload_json = excluded.payload_json
        """,
        (
            run_id,
            version_id,
            window_id,
            utc_now_iso(),
            result["counts"]["pairs_total"],
            result["counts"]["pairs_participating"],
            result["counts"]["pairs_excluded"],
            result["counts"]["tickets_in_scope"],
            result["original_analysis"]["observed_statistic"],
            result["original_analysis"]["randomization"]["two_sided_p_value"],
            result["original_analysis"]["randomization"]["allocation_count"],
            result["original_analysis"]["randomization"]["extreme_allocation_count"],
            result["original_analysis"]["legacy_independent_draw"]["two_sided_p_value"],
            _json.dumps(result, ensure_ascii=False, default=str),
        ),
    )
    conn.execute(
        "DELETE FROM pilot_pair_results WHERE version_id = ? AND window_id = ?",
        (version_id, window_id),
    )
    for pair in result["pairs"]:
        original = pair.get("original") or {}
        actual = pair.get("actual") or {}
        exclusion = pair.get("exclusion") or {}
        conn.execute(
            """
            INSERT INTO pilot_pair_results
                (version_id, window_id, pair_id, district_id, district_name,
                 ticket_id, included, reason_code, reason,
                 treatment_store_id, control_store_id,
                 treatment_pass_rate, control_pass_rate, pair_diff,
                 actual_treatment_store_id, actual_control_store_id,
                 actual_pair_diff)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                window_id,
                pair["pair_id"],
                pair["district_id"],
                pair["district_name"],
                pair["ticket_id"],
                1 if pair["included"] else 0,
                exclusion.get("code"),
                exclusion.get("reason"),
                original.get("treatment_store_id"),
                original.get("control_store_id"),
                original.get("treatment_pass_rate"),
                original.get("control_pass_rate"),
                original.get("pair_diff"),
                actual.get("treatment_store_id"),
                actual.get("control_store_id"),
                actual.get("pair_diff"),
            ),
        )
    conn.commit()
