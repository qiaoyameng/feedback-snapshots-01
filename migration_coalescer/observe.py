"""SQLite readback and independent-connection transition probing.

Every snapshot is taken through fresh ``sqlite3`` connections that are
independent of the Alembic engine that performed the migration.  Write probes
run in their own autocommit connection inside an explicit transaction that is
always rolled back, so they observe enforcement/defaults at a transition state
without mutating it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

from .contracts import ProbeSpec
from .contracts import QuerySpec


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ProbeObservation:
    name: str
    outcome: str  # "ok" | "fail"
    error_type: str | None = None
    error_message: str | None = None
    read_value: Any = None
    rolled_back: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "outcome": self.outcome,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "read_value": self.read_value,
            "rolled_back": self.rolled_back,
        }


@dataclass
class Snapshot:
    db_path: str
    table: str
    exists: bool = False
    create_sql: str | None = None
    columns: list[dict[str, Any]] = field(default_factory=list)
    column_signature: list[tuple[Any, ...]] = field(default_factory=list)
    defaults_normalized: dict[str, str | None] = field(default_factory=dict)
    checks: list[dict[str, str]] = field(default_factory=list)
    foreign_keys: list[dict[str, Any]] = field(default_factory=list)
    indexes: list[dict[str, Any]] = field(default_factory=list)
    row_count: int | None = None
    checksum: list[Any] | None = None
    rows_fingerprint: str | None = None
    queries: dict[str, list[list[Any]]] = field(default_factory=dict)
    probes: dict[str, ProbeObservation] = field(default_factory=dict)
    probe_rows_before: int | None = None
    probe_rows_after: int | None = None
    probe_rollback_ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "table": self.table,
            "exists": self.exists,
            "create_sql": self.create_sql,
            "columns": self.columns,
            "column_signature": [list(c) for c in self.column_signature],
            "defaults_normalized": self.defaults_normalized,
            "checks": self.checks,
            "foreign_keys": self.foreign_keys,
            "indexes": self.indexes,
            "row_count": self.row_count,
            "checksum": self.checksum,
            "rows_fingerprint": self.rows_fingerprint,
            "queries": self.queries,
            "probes": {k: v.to_dict() for k, v in self.probes.items()},
            "probe_rows_before": self.probe_rows_before,
            "probe_rows_after": self.probe_rows_after,
            "probe_rollback_ok": self.probe_rollback_ok,
        }


@dataclass
class DimensionDiff:
    dimension: str
    equal: bool
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"dimension": self.dimension, "equal": self.equal, "detail": self.detail}


@dataclass
class SnapshotDiff:
    equal: bool
    dimensions: list[DimensionDiff] = field(default_factory=list)

    @property
    def changed(self) -> list[DimensionDiff]:
        return [d for d in self.dimensions if not d.equal]

    def to_dict(self) -> dict[str, Any]:
        return {
            "equal": self.equal,
            "changed_dimensions": [d.to_dict() for d in self.changed],
            "dimensions": [d.to_dict() for d in self.dimensions],
        }


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

_PAREN_WRAP = re.compile(r"^\s*\((.*)\)\s*$", re.DOTALL)
_WS = re.compile(r"\s+")


def normalize_default(expr: str | None) -> str | None:
    """Canonicalise a SQLite column default expression for semantic comparison.

    SQLite reports defaults verbatim from the CREATE TABLE text, so the same
    literal default can appear as ``''`` or ``('')`` depending on how Alembic
    re-rendered a reflected clause.  We strip redundant outer parentheses and
    collapse whitespace; behavioural equality is additionally checked via
    default-insert probes.
    """

    if expr is None:
        return None
    text = expr.strip()
    for _ in range(4):
        match = _PAREN_WRAP.match(text)
        if not match:
            break
        inner = match.group(1).strip()
        # Only strip when the parentheses are a single wrapping group.
        depth = 0
        wrapping = True
        for idx, ch in enumerate(inner):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx != len(inner) - 1:
                    wrapping = False
                    break
        if wrapping and depth == 0:
            text = inner
        else:
            break
    return _WS.sub(" ", text).strip().lower()


def normalize_expr(expr: str) -> str:
    return _WS.sub(" ", expr.strip()).strip()


def _parse_checks(create_sql: str | None) -> list[dict[str, str]]:
    """Extract named/unnamed CHECK constraints from a SQLite CREATE TABLE."""

    if not create_sql:
        return []
    checks: list[dict[str, str]] = []
    # Match CONSTRAINT ["]name["] CHECK ( ... ) with parenthesis balancing.
    pattern = re.compile(
        r"CONSTRAINT\s+(?:\"([^\"]+)\"|`([^`]+)`|([A-Za-z_][\w$]*))\s+CHECK\s*",
        re.IGNORECASE,
    )
    for match in pattern.finditer(create_sql):
        name = next(g for g in match.groups() if g is not None)
        start = match.end()
        expr, end = _balanced_parens(create_sql, start)
        if expr is not None:
            checks.append({"name": name, "expr": normalize_expr(expr)})
    # Bare CHECK (...) not preceded by CONSTRAINT within a small scan.
    for match in re.finditer(r"(?<![A-Za-z_])CHECK\s*", create_sql, re.IGNORECASE):
        prefix = create_sql[: match.start()]
        if re.search(r"CONSTRAINT\s+(?:\"[^\"]+\"|`[^`]+`|[A-Za-z_][\w$]*)\s*$", prefix):
            continue
        start = match.end()
        expr, _ = _balanced_parens(create_sql, start)
        if expr is not None:
            checks.append({"name": "", "expr": normalize_expr(expr)})
    # De-duplicate by (name, expr).
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, str]] = []
    for check in checks:
        key = (check["name"], check["expr"])
        if key not in seen:
            seen.add(key)
            result.append(check)
    return sorted(result, key=lambda c: (c["name"], c["expr"]))


def _balanced_parens(text: str, open_index: int) -> tuple[str | None, int]:
    if open_index >= len(text) or text[open_index] != "(":
        return None, open_index
    depth = 0
    in_single = in_double = in_back = False
    i = open_index
    while i < len(text):
        ch = text[i]
        if ch == "'" and not in_double and not in_back:
            in_single = not in_single
        elif ch == '"' and not in_single and not in_back:
            in_double = not in_double
        elif ch == "`" and not in_single and not in_double:
            in_back = not in_back
        elif not in_single and not in_double and not in_back:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[open_index + 1 : i], i + 1
        i += 1
    return None, len(text)


# ---------------------------------------------------------------------------
# Probe execution
# ---------------------------------------------------------------------------


def run_probe(db_path: str | Path, probe: ProbeSpec) -> ProbeObservation:
    """Execute one write trial on a fresh independent connection, roll back."""

    path = str(db_path)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
    try:
        conn.execute("BEGIN")
        read_value: Any = None
        try:
            cursor = conn.execute(probe.sql, probe.params)
            if probe.read_sql:
                read_cursor = conn.execute(probe.read_sql, probe.read_params)
                row = read_cursor.fetchone()
                read_value = row[0] if row else None
            conn.execute("ROLLBACK")
            return ProbeObservation(
                name=probe.name,
                outcome="ok",
                read_value=read_value,
                rolled_back=True,
            )
        except sqlite3.Error as exc:  # IntegrityError is a subclass
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return ProbeObservation(
                name=probe.name,
                outcome="fail",
                error_type=type(exc).__name__,
                error_message=str(exc),
                read_value=read_value,
                rolled_back=True,
            )
    finally:
        conn.close()


def _query_rows(conn: sqlite3.Connection, spec: QuerySpec) -> list[list[Any]]:
    cursor = conn.execute(spec.sql, spec.params)
    rows = [list(row) for row in cursor.fetchall()]
    if spec.sort_rows:
        rows.sort(key=lambda r: json.dumps(r, default=str, ensure_ascii=False))
    return rows


def _fingerprint_rows(conn: sqlite3.Connection, table: str) -> str | None:
    try:
        cursor = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
    except sqlite3.Error:
        return None
    columns = [desc[0] for desc in cursor.description]
    digest = hashlib.sha256()
    digest.update(json.dumps(columns, default=str).encode())
    for row in cursor.fetchall():
        digest.update(json.dumps(list(row), default=str, ensure_ascii=False).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# ---------------------------------------------------------------------------
# Snapshot capture
# ---------------------------------------------------------------------------


def capture_snapshot(
    db_path: str | Path,
    table: str,
    *,
    queries: tuple[QuerySpec, ...] = (),
    probes: tuple[ProbeSpec, ...] = (),
    checksum_sql: str | None = None,
    fingerprint_limit: int = 20_000,
) -> Snapshot:
    """Read the committed state of ``table`` and run the probe battery."""

    path = Path(db_path)
    snapshot = Snapshot(db_path=str(path), table=table)
    if not path.exists():
        snapshot.exists = False
        return snapshot

    read_conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
    try:
        master = read_conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name = ?",
            (table,),
        ).fetchone()
        if master is None:
            snapshot.exists = False
            return snapshot
        snapshot.exists = True
        snapshot.create_sql = master[0]

        table_info = read_conn.execute(
            f"PRAGMA table_info({_quote_ident(table)})"
        ).fetchall()
        for cid, name, col_type, notnull, dflt, pk in table_info:
            snapshot.columns.append(
                {
                    "cid": cid,
                    "name": name,
                    "type": col_type,
                    "notnull": bool(notnull),
                    "default": dflt,
                    "pk": bool(pk),
                }
            )
            snapshot.column_signature.append(
                (name, (col_type or "").upper(), bool(notnull), pk)
            )
            snapshot.defaults_normalized[name] = normalize_default(dflt)

        snapshot.checks = _parse_checks(snapshot.create_sql)

        for fk in read_conn.execute(
            f"PRAGMA foreign_key_list({_quote_ident(table)})"
        ).fetchall():
            snapshot.foreign_keys.append(
                {
                    "id": fk[0],
                    "seq": fk[1],
                    "table": fk[2],
                    "from": fk[3],
                    "to": fk[4],
                    "on_update": fk[5],
                    "on_delete": fk[6],
                    "match": fk[7],
                }
            )

        for idx in read_conn.execute(
            f"PRAGMA index_list({_quote_ident(table)})"
        ).fetchall():
            idx_name = idx[1]
            info = read_conn.execute(
                f"PRAGMA index_info({_quote_ident(idx_name)})"
            ).fetchall()
            snapshot.indexes.append(
                {
                    "name": idx_name,
                    "unique": bool(idx[2]),
                    "origin": idx[3],
                    "columns": [row[2] for row in info],
                }
            )
        snapshot.indexes.sort(key=lambda i: i["name"])

        snapshot.row_count = read_conn.execute(
            f"SELECT COUNT(*) FROM {_quote_ident(table)}"
        ).fetchone()[0]

        if checksum_sql:
            try:
                snapshot.checksum = list(
                    read_conn.execute(checksum_sql).fetchone()
                )
            except sqlite3.Error:
                snapshot.checksum = None

        if snapshot.row_count <= fingerprint_limit:
            snapshot.rows_fingerprint = _fingerprint_rows(read_conn, table)

        for spec in queries:
            try:
                snapshot.queries[spec.name] = _query_rows(read_conn, spec)
            except sqlite3.Error as exc:
                snapshot.queries[spec.name] = [["__query_error__", str(exc)]]
    finally:
        read_conn.close()

    # Independent-connection write battery with rollback isolation check.
    count_conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        before = count_conn.execute(
            f"SELECT COUNT(*) FROM {_quote_ident(table)}"
        ).fetchone()[0]
    finally:
        count_conn.close()
    snapshot.probe_rows_before = before

    for probe in probes:
        snapshot.probes[probe.name] = run_probe(path, probe)

    count_conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        after = count_conn.execute(
            f"SELECT COUNT(*) FROM {_quote_ident(table)}"
        ).fetchone()[0]
    finally:
        count_conn.close()
    snapshot.probe_rows_after = after
    snapshot.probe_rollback_ok = before == after
    return snapshot


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _probe_comparable(obs: ProbeObservation) -> dict[str, Any]:
    message = obs.error_message or ""
    # Normalise volatile whitespace; keep constraint names and error classes.
    message = _WS.sub(" ", message).strip()
    return {
        "outcome": obs.outcome,
        "error_type": obs.error_type,
        "error_message": message,
        "read_value": obs.read_value,
    }


def compare_snapshots(a: Snapshot, b: Snapshot) -> SnapshotDiff:
    """Compare two transition snapshots on every delivery-visible dimension."""

    dimensions: list[DimensionDiff] = []

    dimensions.append(
        DimensionDiff(
            "existence",
            a.exists == b.exists,
            {"a": a.exists, "b": b.exists},
        )
    )

    dimensions.append(
        DimensionDiff(
            "columns",
            a.column_signature == b.column_signature,
            {
                "a": a.column_signature,
                "b": b.column_signature,
            },
        )
    )

    dimensions.append(
        DimensionDiff(
            "defaults_normalized",
            a.defaults_normalized == b.defaults_normalized,
            {"a": a.defaults_normalized, "b": b.defaults_normalized},
        )
    )

    dimensions.append(
        DimensionDiff(
            "check_constraints",
            a.checks == b.checks,
            {"a": a.checks, "b": b.checks},
        )
    )

    dimensions.append(
        DimensionDiff(
            "foreign_keys",
            a.foreign_keys == b.foreign_keys,
            {"a": a.foreign_keys, "b": b.foreign_keys},
        )
    )

    dimensions.append(
        DimensionDiff(
            "indexes",
            a.indexes == b.indexes,
            {"a": a.indexes, "b": b.indexes},
        )
    )

    dimensions.append(
        DimensionDiff(
            "row_count",
            a.row_count == b.row_count,
            {"a": a.row_count, "b": b.row_count},
        )
    )

    dimensions.append(
        DimensionDiff(
            "checksum",
            a.checksum == b.checksum,
            {"a": a.checksum, "b": b.checksum},
        )
    )

    if a.rows_fingerprint is not None and b.rows_fingerprint is not None:
        dimensions.append(
            DimensionDiff(
                "rows_fingerprint",
                a.rows_fingerprint == b.rows_fingerprint,
                {
                    "a": a.rows_fingerprint,
                    "b": b.rows_fingerprint,
                },
            )
        )

    dimensions.append(
        DimensionDiff(
            "query_results",
            a.queries == b.queries,
            {"a": a.queries, "b": b.queries},
        )
    )

    probe_names = sorted(set(a.probes) | set(b.probes))
    probe_detail: dict[str, Any] = {}
    probes_equal = True
    for name in probe_names:
        pa = a.probes.get(name)
        pb = b.probes.get(name)
        ca = _probe_comparable(pa) if pa else None
        cb = _probe_comparable(pb) if pb else None
        probe_detail[name] = {"a": ca, "b": cb}
        if ca != cb:
            probes_equal = False
    dimensions.append(
        DimensionDiff(
            "write_probes",
            probes_equal,
            {"probes": probe_detail},
        )
    )

    dimensions.append(
        DimensionDiff(
            "probe_rollback",
            a.probe_rollback_ok and b.probe_rollback_ok,
            {
                "a_before": a.probe_rows_before,
                "a_after": a.probe_rows_after,
                "b_before": b.probe_rows_before,
                "b_after": b.probe_rows_after,
            },
        )
    )

    return SnapshotDiff(
        equal=all(d.equal for d in dimensions),
        dimensions=dimensions,
    )


def check_expectations(
    snapshot: Snapshot,
    expectations: dict[str, Any],
) -> list[dict[str, Any]]:
    """Verify declared probe expectations against observed probe outcomes."""

    results: list[dict[str, Any]] = []
    for name, expectation in expectations.items():
        observed = snapshot.probes.get(name)
        if observed is None:
            results.append(
                {
                    "probe": name,
                    "ok": False,
                    "reason": "probe_not_run",
                    "expected": _expectation_dict(expectation),
                    "observed": None,
                }
            )
            continue
        ok = observed.outcome == expectation.expect
        if ok and expectation.fail_regex and observed.error_message:
            ok = re.search(expectation.fail_regex, observed.error_message) is not None
        if ok and expectation.read_value is not None:
            ok = observed.read_value == expectation.read_value
        results.append(
            {
                "probe": name,
                "ok": ok,
                "expected": _expectation_dict(expectation),
                "observed": observed.to_dict(),
            }
        )
    return results


def _expectation_dict(expectation: Any) -> dict[str, Any]:
    return {
        "expect": expectation.expect,
        "fail_regex": expectation.fail_regex,
        "read_value": expectation.read_value,
    }
