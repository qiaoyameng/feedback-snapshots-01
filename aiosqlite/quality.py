# Copyright Amethyst Reese
# Licensed under the MIT license

"""
Versioned quality reports for aiosqlite.

The quality desk can change how a raw measurement is converted into a reported
value while old exports are still running.  This module keeps every rule
version immutable, records which version produced every published value, and
supports a gradual expression-index migration.

The important properties are:

* A rule version is bound to a version-qualified SQL function, for example
  ``quality_measure_v1``.  Publishing a new rule never changes the meaning of
  an existing function or of an existing expression index.
* A publication stores its report rows, the rule version used for each row,
  the rule calls made while publishing it and the SQL used to build it.  Both
  historical and current publications remain readable after reconnecting.
* A source with two different effective rule declarations is withheld as
  ``conflict``.  A source without a declaration or without required
  provenance is ``pending``.  Neither state is ever reported as a value.
* The legacy expression index can be diagnosed without guessing: the same
  query is run once through the index and once with index access disabled.
  Comparing those results distinguishes a connection that still has the old
  function registered from an index that still contains old candidates.

The module is intentionally built on the public ``aiosqlite`` connection API;
it does not require a custom connection class.
"""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from .core import Connection

__all__ = [
    "RuleVersion",
    "RuleCall",
    "ReportRow",
    "Diagnosis",
    "RuleBook",
    "QualityDesk",
    "PublicationSnapshot",
    "DEFAULT_RULES",
    "REFERENCE_PUBLICATIONS",
    "seed_reference_scenario",
]

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _check_identifier(value: str, what: str) -> str:
    if not _IDENTIFIER.match(value):
        raise ValueError(f"invalid {what}: {value!r}")
    return value


@dataclass(frozen=True)
class RuleVersion:
    """An immutable conversion from a raw value to a reported measurement."""

    version: str
    numerator: int = 1
    denominator: int = 1
    requires_provenance: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        _check_identifier(self.version, "rule version")
        if self.denominator == 0:
            raise ValueError("rule denominator must not be zero")
        if self.numerator <= 0 or self.denominator <= 0:
            raise ValueError("rule numerator and denominator must be positive")

    @property
    def function_name(self) -> str:
        return f"quality_measure_{self.version}"

    @property
    def index_name(self) -> str:
        return f"quality_measure_idx_{self.version}"

    def apply(self, raw_value: Any) -> Optional[int]:
        """Apply the rule using SQLite-compatible integer arithmetic."""
        if raw_value is None:
            return None
        try:
            return int(raw_value) * self.numerator // self.denominator
        except (TypeError, ValueError):
            return None


DEFAULT_RULES: Tuple[RuleVersion, ...] = (
    RuleVersion("v1", 1, 1, False, "legacy whole-unit measurement"),
    RuleVersion(
        "v2",
        1,
        2,
        True,
        "half-unit measurement with issuer provenance",
    ),
)

#: The two publication identifiers used by the reference scenario.
REFERENCE_PUBLICATIONS: Mapping[str, str] = {
    "2025-Q4": "legacy quarter",
    "2026-Q1": "current quarter",
}


@dataclass(frozen=True)
class RuleCall:
    """A real invocation of a registered SQL rule function."""

    phase: str
    version: str
    function_name: str
    raw_value: Optional[int]
    measured_value: Optional[int]
    called_at: str


@dataclass(frozen=True)
class ReportRow:
    """One materialized row of a publication."""

    publication_id: str
    row_id: str
    source: str
    raw_value: int
    applied_rule: Optional[str]
    measure: Optional[int]
    status: str
    issuer: Optional[str] = None
    evidence: Optional[str] = None


@dataclass(frozen=True)
class Diagnosis:
    """The result of comparing the indexed, scanned and versioned paths."""

    publication_id: str
    cause: str
    indexed: Tuple[Tuple[str, Optional[int]], ...]
    scanned: Tuple[Tuple[str, Optional[int]], ...]
    expected: Tuple[Tuple[str, Optional[int]], ...]
    legacy_probe: Optional[int]
    expected_probe: Optional[int]
    indexed_probe: Optional[int]
    scanned_probe: Optional[int]
    connection_probe: Optional[int]
    integrity_check: Tuple[str, ...]
    query_plans: Mapping[str, Tuple[str, ...]]
    details: Mapping[str, Any]

    @property
    def safe_to_report(self) -> bool:
        """Only a fully agreeing generation may be published."""
        return self.cause == "ok"

    @property
    def versioned_path_is_safe(self) -> bool:
        """The version-aware entry point is safe even during an alias swap."""
        return not self.index_is_stale and (
            self.scanned == self.expected and self.indexed == self.expected
        )

    @property
    def connection_rule_is_old(self) -> bool:
        return self.connection_probe != self.expected_probe

    @property
    def index_is_stale(self) -> bool:
        return self.indexed_probe != self.scanned_probe


class RuleBook:
    """Register immutable rule versions on one or more connections.

    The book also captures invocations made by the SQLite worker thread so a
    publication can persist the actual rule calls that produced its values.
    """

    def __init__(self, rules: Iterable[RuleVersion] = DEFAULT_RULES) -> None:
        self._rules: Dict[str, RuleVersion] = {}
        for rule in rules:
            existing = self._rules.get(rule.version)
            if existing is not None and existing != rule:
                raise ValueError(f"rule version already registered: {rule.version}")
            self._rules[rule.version] = rule
        self._calls: List[RuleCall] = []
        self._phase: Optional[str] = None
        self._collecting = False

    @property
    def rules(self) -> Mapping[str, RuleVersion]:
        return dict(self._rules)

    def add(self, rule: RuleVersion) -> RuleVersion:
        """Register a rule version; existing definitions are immutable."""
        existing = self._rules.get(rule.version)
        if existing is not None and existing != rule:
            raise ValueError(f"rule version already registered: {rule.version}")
        self._rules[rule.version] = rule
        return rule

    def get(self, version: str) -> RuleVersion:
        try:
            return self._rules[version]
        except KeyError:
            raise KeyError(f"unknown rule version: {version}") from None

    def _function(
        self, rule: RuleVersion, exposed_name: str
    ) -> Callable[[Any], Optional[int]]:
        def measure(raw_value: Any) -> Optional[int]:
            result = rule.apply(raw_value)
            if self._collecting:
                self._calls.append(
                    RuleCall(
                        phase=self._phase or "",
                        version=rule.version,
                        function_name=exposed_name,
                        raw_value=raw_value,
                        measured_value=result,
                        called_at=_utcnow(),
                    )
                )
            return result

        measure.__name__ = exposed_name
        return measure

    def begin_capture(self, phase: str) -> None:
        if self._collecting:
            raise RuntimeError("rule call capture is already active")
        self._calls = []
        self._phase = phase
        self._collecting = True

    def end_capture(self) -> List[RuleCall]:
        self._collecting = False
        calls = list(self._calls)
        self._calls = []
        self._phase = None
        return calls

    def cancel_capture(self) -> None:
        self._collecting = False
        self._calls = []
        self._phase = None

    async def install_versioned(self, db: Connection) -> None:
        """Register each rule under its version-qualified function name."""
        for rule in self._rules.values():
            await db.create_function(
                rule.function_name,
                1,
                self._function(rule, rule.function_name),
                deterministic=True,
            )

    async def install_alias(self, db: Connection, name: str, version: str) -> None:
        """Register a rule under a shared, unversioned function name."""
        _check_identifier(name, "function name")
        rule = self.get(version)
        await db.create_function(
            name,
            1,
            self._function(rule, name),
            deterministic=True,
        )


_QUALITY_TABLES = """
CREATE TABLE IF NOT EXISTS quality_rule (
    version TEXT PRIMARY KEY,
    numerator INTEGER NOT NULL,
    denominator INTEGER NOT NULL CHECK (denominator <> 0),
    requires_provenance INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS quality_publication (
    publication_id TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    ordinal INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quality_setting (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quality_row (
    publication_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    source TEXT NOT NULL,
    raw_value INTEGER NOT NULL,
    provenance TEXT,
    PRIMARY KEY (publication_id, row_id),
    UNIQUE (publication_id, source),
    FOREIGN KEY (publication_id)
        REFERENCES quality_publication (publication_id)
);

CREATE TABLE IF NOT EXISTS quality_declaration (
    declaration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id TEXT NOT NULL,
    source TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (publication_id)
        REFERENCES quality_publication (publication_id),
    FOREIGN KEY (rule_version) REFERENCES quality_rule (version)
);

CREATE INDEX IF NOT EXISTS quality_declaration_source
    ON quality_declaration (publication_id, source);

CREATE INDEX IF NOT EXISTS quality_row_publication
    ON quality_row (publication_id, source);

CREATE TABLE IF NOT EXISTS quality_report (
    publication_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    source TEXT NOT NULL,
    raw_value INTEGER NOT NULL,
    applied_rule TEXT,
    measure INTEGER,
    status TEXT NOT NULL,
    issuer TEXT,
    evidence TEXT,
    reported_at TEXT NOT NULL,
    PRIMARY KEY (publication_id, row_id),
    FOREIGN KEY (publication_id)
        REFERENCES quality_publication (publication_id)
);

CREATE TABLE IF NOT EXISTS quality_rule_call (
    call_id INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id TEXT,
    phase TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    function_name TEXT NOT NULL,
    raw_value INTEGER,
    measured_value INTEGER,
    called_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quality_audit (
    publication_id TEXT PRIMARY KEY,
    generated_at TEXT NOT NULL,
    report_sql TEXT NOT NULL,
    rule_versions TEXT NOT NULL,
    result_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quality_diagnosis (
    diagnosis_id INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    cause TEXT NOT NULL,
    details TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quality_entrypoint (
    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id TEXT NOT NULL,
    entrypoint TEXT NOT NULL,
    measured_at TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    query_plan TEXT NOT NULL,
    result_json TEXT NOT NULL,
    calls_json TEXT NOT NULL,
    probes_json TEXT NOT NULL
);
"""

_QUALITY_VIEWS = """
DROP VIEW IF EXISTS quality_row_status;
DROP VIEW IF EXISTS quality_rule_usage;

CREATE VIEW quality_row_status AS
WITH declarations AS (
    SELECT
        publication_id,
        source,
        COUNT(*) AS declaration_count,
        COUNT(DISTINCT rule_version) AS version_count,
        MIN(rule_version) AS declared_rule,
        MIN(issuer) AS issuer,
        MIN(evidence) AS evidence,
        MAX(
            CASE
                WHEN TRIM(issuer) <> '' AND TRIM(evidence) <> ''
                THEN 1
                ELSE 0
            END
        ) AS has_evidence
    FROM quality_declaration
    GROUP BY publication_id, source
)
SELECT
    r.publication_id,
    r.row_id,
    r.source,
    r.raw_value,
    r.provenance,
    d.declaration_count,
    d.version_count,
    d.declared_rule,
    d.issuer,
    d.evidence,
    rv.numerator,
    rv.denominator,
    rv.requires_provenance,
    CASE
        WHEN d.declaration_count IS NULL THEN 'pending'
        WHEN d.version_count > 1 THEN 'conflict'
        WHEN rv.version IS NULL THEN 'pending'
        WHEN rv.requires_provenance = 1
             AND (
                 COALESCE(TRIM(r.provenance), '') = ''
                 OR d.has_evidence = 0
             )
            THEN 'pending'
        ELSE 'confirmed'
    END AS status
FROM quality_row r
LEFT JOIN declarations d
    ON d.publication_id = r.publication_id
   AND d.source = r.source
LEFT JOIN quality_rule rv
    ON rv.version = d.declared_rule;

CREATE VIEW quality_rule_usage AS
SELECT
    publication_id,
    applied_rule AS rule_version,
    COUNT(*) AS row_count
FROM quality_report
WHERE status = 'confirmed'
GROUP BY publication_id, applied_rule;

DROP VIEW IF EXISTS quality_row_status_scan;

CREATE VIEW quality_row_status_scan AS
WITH declarations AS (
    SELECT
        publication_id,
        source,
        COUNT(*) AS declaration_count,
        COUNT(DISTINCT rule_version) AS version_count,
        MIN(rule_version) AS declared_rule,
        MIN(issuer) AS issuer,
        MIN(evidence) AS evidence,
        MAX(
            CASE
                WHEN TRIM(issuer) <> '' AND TRIM(evidence) <> ''
                THEN 1
                ELSE 0
            END
        ) AS has_evidence
    FROM quality_declaration
    GROUP BY publication_id, source
)
SELECT
    r.publication_id,
    r.row_id,
    r.source,
    r.raw_value,
    r.provenance,
    d.declaration_count,
    d.version_count,
    d.declared_rule,
    d.issuer,
    d.evidence,
    rv.numerator,
    rv.denominator,
    rv.requires_provenance,
    CASE
        WHEN d.declaration_count IS NULL THEN 'pending'
        WHEN d.version_count > 1 THEN 'conflict'
        WHEN rv.version IS NULL THEN 'pending'
        WHEN rv.requires_provenance = 1
             AND (
                 COALESCE(TRIM(r.provenance), '') = ''
                 OR d.has_evidence = 0
             )
            THEN 'pending'
        ELSE 'confirmed'
    END AS status
FROM quality_row r NOT INDEXED
LEFT JOIN declarations d
    ON d.publication_id = r.publication_id
   AND d.source = r.source
LEFT JOIN quality_rule rv
    ON rv.version = d.declared_rule;
"""


class PublicationSnapshot:
    """A read transaction pinned to one publication.

    Opening the snapshot before a new release starts keeps a consistent view
    until the context manager exits.  The materialized report is also durable
    on its own, which covers a connection being closed and reopened.
    """

    def __init__(self, desk: "QualityDesk", publication_id: str) -> None:
        self._desk = desk
        self.publication_id = publication_id
        self._owns_transaction = False

    async def __aenter__(self) -> "PublicationSnapshot":
        if not self._desk.db.in_transaction:
            await self._desk.db.execute("BEGIN")
            self._owns_transaction = True
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if not self._owns_transaction:
            return
        if exc_type is None:
            await self._desk.db.commit()
        else:
            await self._desk.db.rollback()

    async def report(
        self, *, max_measure: Optional[int] = None, include_pending: bool = True
    ) -> List[ReportRow]:
        return await self._desk.report(
            self.publication_id,
            max_measure=max_measure,
            include_pending=include_pending,
        )


class QualityDesk:
    """Publish and inspect versioned quality reports on an aiosqlite connection."""

    def __init__(
        self,
        db: Connection,
        rules: Iterable[RuleVersion] = DEFAULT_RULES,
        *,
        legacy_version: str = "v1",
    ) -> None:
        self.db = db
        self.rules = RuleBook(rules)
        self.legacy_version = self.rules.get(legacy_version).version
        self._capture_lock = asyncio.Lock()
        self._installed = False

    # ------------------------------------------------------------------
    # Schema and rule registration
    async def install(self, *, rebuild_legacy_index: bool = False) -> None:
        """Create the schema, rule rows, functions and expression indexes."""
        await self.db.execute("PRAGMA busy_timeout = 5000")
        await self.db.execute("PRAGMA journal_mode = WAL")

        await self.db.executescript(_QUALITY_TABLES)
        await self._ensure_rule_rows()
        await self.db.executescript(_QUALITY_VIEWS)
        await self._restore_legacy_binding()

        await self.rules.install_versioned(self.db)
        await self.rules.install_alias(self.db, "quality_measure", self.legacy_version)

        for rule in self.rules.rules.values():
            await self.db.execute(
                f"CREATE INDEX IF NOT EXISTS {rule.index_name} "
                f"ON quality_row ({rule.function_name}(raw_value))"
            )

        if rebuild_legacy_index:
            await self._rebuild_legacy_index()
        else:
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS legacy_quality_measure_idx "
                "ON quality_row (quality_measure(raw_value))"
            )

        await self.db.commit()
        self._installed = True

    async def _restore_legacy_binding(self) -> None:
        async with self.db.execute(
            "SELECT value FROM quality_setting WHERE name = 'legacy_rule_version'"
        ) as cursor:
            row = await cursor.fetchone()
        if row is not None and row[0] in self.rules.rules:
            self.legacy_version = str(row[0])
        else:
            await self.db.execute(
                "INSERT OR REPLACE INTO quality_setting (name, value) "
                "VALUES ('legacy_rule_version', ?)",
                (self.legacy_version,),
            )

    async def _save_legacy_binding(self) -> None:
        await self.db.execute(
            "INSERT OR REPLACE INTO quality_setting (name, value) "
            "VALUES ('legacy_rule_version', ?)",
            (self.legacy_version,),
        )

    async def _ensure_rule_rows(self) -> None:
        for rule in self.rules.rules.values():
            async with self.db.execute(
                "SELECT numerator, denominator, requires_provenance, description "
                "FROM quality_rule WHERE version = ?",
                (rule.version,),
            ) as cursor:
                row = await cursor.fetchone()
            expected = (
                rule.numerator,
                rule.denominator,
                int(rule.requires_provenance),
                rule.description,
            )
            if row is None:
                await self.db.execute(
                    "INSERT INTO quality_rule "
                    "(version, numerator, denominator, requires_provenance, "
                    "description) VALUES (?, ?, ?, ?, ?)",
                    (rule.version, *expected),
                )
            elif tuple(row) != expected:
                raise ValueError(
                    f"database rule {rule.version!r} does not match the immutable "
                    f"rule definition: {tuple(row)!r} != {expected!r}"
                )

    async def register_publication(
        self, publication_id: str, label: str = "", ordinal: int = 0
    ) -> None:
        if not publication_id or not re.match(
            r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$", publication_id
        ):
            raise ValueError(f"invalid publication id: {publication_id!r}")
        await self.db.execute(
            "INSERT OR IGNORE INTO quality_publication "
            "(publication_id, label, ordinal, created_at) VALUES (?, ?, ?, ?)",
            (publication_id, label, ordinal, _utcnow()),
        )
        await self.db.commit()

    async def add_rows(
        self, publication_id: str, rows: Iterable[Any]
    ) -> None:
        """Add rows as ``(row_id, source, raw_value, provenance)`` tuples."""
        values = []
        for row in rows:
            if isinstance(row, Mapping):
                values.append(
                    (
                        publication_id,
                        row["row_id"],
                        row["source"],
                        int(row["raw_value"]),
                        row.get("provenance"),
                    )
                )
            else:
                row_tuple = tuple(row)
                if len(row_tuple) == 3:
                    row_tuple = (*row_tuple, None)
                values.append((publication_id, *row_tuple))
        await self.db.executemany(
            "INSERT OR REPLACE INTO quality_row "
            "(publication_id, row_id, source, raw_value, provenance) "
            "VALUES (?, ?, ?, ?, ?)",
            values,
        )
        await self.db.commit()

    async def insert_declarations(
        self,
        publication_id: str,
        declarations: Iterable[Any],
    ) -> None:
        """Add declarations without committing, for an index-generation swap."""
        values = []
        for declaration in declarations:
            if isinstance(declaration, Mapping):
                version = declaration["rule_version"]
                values.append(
                    (
                        publication_id,
                        declaration["source"],
                        version,
                        declaration.get("issuer", ""),
                        declaration.get("evidence", ""),
                    )
                )
            else:
                declaration = tuple(declaration)
                version = declaration[1]
                values.append((publication_id, *declaration))
            self.rules.get(version)
        await self.db.executemany(
            "INSERT INTO quality_declaration "
            "(publication_id, source, rule_version, issuer, evidence) "
            "VALUES (?, ?, ?, ?, ?)",
            values,
        )

    async def add_declarations(
        self, publication_id: str, declarations: Iterable[Any]
    ) -> None:
        """Add declarations ``(source, rule_version, issuer, evidence)``."""
        await self.insert_declarations(publication_id, declarations)
        await self.db.commit()

    async def replace_declarations_atomically(
        self,
        publication_id: str,
        declarations: Iterable[Any],
        *,
        new_legacy_version: str,
    ) -> None:
        """Swap declarations and the legacy binding/index in one transaction.

        Readers either see the complete old generation or the complete new
        one.  The alias, the declaration rows and the legacy expression index
        are changed together, so no window exists where the report says v2 but
        the index still says v1.
        """
        rule = self.rules.get(new_legacy_version)
        owns_transaction = not self.db.in_transaction
        if owns_transaction:
            await self.db.execute("BEGIN IMMEDIATE")
        try:
            await self.db.execute(
                "DELETE FROM quality_declaration WHERE publication_id = ?",
                (publication_id,),
            )
            await self.insert_declarations(publication_id, declarations)
            await self.rules.install_alias(
                self.db, "quality_measure", rule.version
            )
            self.legacy_version = rule.version
            await self._save_legacy_binding()
            await self._rebuild_legacy_index()
            if owns_transaction:
                await self.db.commit()
        except BaseException:
            if owns_transaction and self.db.in_transaction:
                await self.db.rollback()
            raise

    async def publish(
        self, publication_id: str, *, replace: bool = False
    ) -> Dict[str, Any]:
        """Materialize a publication using the rule declared for each row."""
        async with self._capture_lock:
            self.rules.begin_capture("publish")
            owns_transaction = not self.db.in_transaction
            if owns_transaction:
                await self.db.execute("BEGIN IMMEDIATE")
            try:
                await self._prepare_publication(publication_id, replace=replace)
                computed, report_sql = await self._compute_report_values(publication_id)
                now = _utcnow()
                report_values = await self._store_report_rows(
                    publication_id, computed, now
                )

                calls = self.rules.end_capture()
                await self._store_calls(publication_id, calls)
                await self._store_audit(
                    publication_id, now, report_sql, report_values
                )
                if owns_transaction:
                    await self.db.commit()
            except BaseException:
                self.rules.cancel_capture()
                if owns_transaction and self.db.in_transaction:
                    await self.db.rollback()
                raise

        return await self.artifact(publication_id)

    async def _prepare_publication(
        self, publication_id: str, *, replace: bool
    ) -> None:
        async with self.db.execute(
            "SELECT label FROM quality_publication WHERE publication_id = ?",
            (publication_id,),
        ) as cursor:
            publication = await cursor.fetchone()
        if publication is None:
            raise KeyError(f"unknown publication: {publication_id}")

        async with self.db.execute(
            "SELECT 1 FROM quality_report WHERE publication_id = ? LIMIT 1",
            (publication_id,),
        ) as cursor:
            already_published = await cursor.fetchone() is not None
        if already_published and not replace:
            raise ValueError(
                f"publication already exists: {publication_id}; "
                "published reports are immutable"
            )
        if not already_published:
            return
        for table in ("quality_report", "quality_rule_call", "quality_audit"):
            await self.db.execute(
                f"DELETE FROM {table} WHERE publication_id = ?",
                (publication_id,),
            )

    async def _compute_report_values(
        self, publication_id: str
    ) -> Tuple[Dict[str, Optional[int]], List[str]]:
        computed: Dict[str, Optional[int]] = {}
        report_sql: List[str] = []
        for version in sorted(self.rules.rules):
            rule = self.rules.get(version)
            sql = (
                "SELECT row_id, "
                f"{rule.function_name}(raw_value) AS measure "
                "FROM quality_row_status "
                "WHERE publication_id = ? AND status = 'confirmed' "
                "AND declared_rule = ? ORDER BY row_id"
            )
            report_sql.append(sql)
            async with self.db.execute(sql, (publication_id, version)) as cursor:
                for row_id, measure in await cursor.fetchall():
                    computed[row_id] = measure
        return computed, report_sql

    async def _store_report_rows(
        self,
        publication_id: str,
        computed: Mapping[str, Optional[int]],
        now: str,
    ) -> List[Tuple[Any, ...]]:
        async with self.db.execute(
            "SELECT row_id, source, raw_value, declared_rule, status, "
            "issuer, evidence FROM quality_row_status "
            "WHERE publication_id = ? ORDER BY row_id",
            (publication_id,),
        ) as cursor:
            status_rows = [tuple(row) for row in await cursor.fetchall()]

        report_values = []
        for (
            row_id,
            source,
            raw_value,
            declared,
            status,
            issuer,
            evidence,
        ) in status_rows:
            measure = computed.get(row_id) if status == "confirmed" else None
            report_values.append(
                (
                    publication_id,
                    row_id,
                    source,
                    raw_value,
                    declared,
                    measure,
                    status,
                    issuer,
                    evidence,
                    now,
                )
            )

        await self.db.executemany(
            "INSERT INTO quality_report "
            "(publication_id, row_id, source, raw_value, applied_rule, "
            "measure, status, issuer, evidence, reported_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            report_values,
        )
        return report_values

    async def _store_audit(
        self,
        publication_id: str,
        now: str,
        report_sql: Sequence[str],
        report_values: Sequence[Tuple[Any, ...]],
    ) -> None:
        result = [
            {
                "publication_id": item[0],
                "row_id": item[1],
                "source": item[2],
                "raw_value": item[3],
                "applied_rule": item[4],
                "measure": item[5],
                "status": item[6],
                "issuer": item[7],
                "evidence": item[8],
            }
            for item in report_values
        ]
        await self.db.execute(
            "INSERT OR REPLACE INTO quality_audit "
            "(publication_id, generated_at, report_sql, rule_versions, "
            "result_json) VALUES (?, ?, ?, ?, ?)",
            (
                publication_id,
                now,
                json.dumps(report_sql),
                json.dumps(sorted(self.rules.rules)),
                json.dumps(result, sort_keys=True),
            ),
        )

    async def _store_calls(
        self, publication_id: Optional[str], calls: Sequence[RuleCall]
    ) -> None:
        if not calls:
            return
        await self.db.executemany(
            "INSERT INTO quality_rule_call "
            "(publication_id, phase, rule_version, function_name, raw_value, "
            "measured_value, called_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    publication_id,
                    call.phase,
                    call.version,
                    call.function_name,
                    call.raw_value,
                    call.measured_value,
                    call.called_at,
                )
                for call in calls
            ],
        )

    async def report(
        self,
        publication_id: str,
        *,
        max_measure: Optional[int] = None,
        include_pending: bool = True,
    ) -> List[ReportRow]:
        """Read the materialized report; no current-rule lookup is involved."""
        sql = (
            "SELECT publication_id, row_id, source, raw_value, applied_rule, "
            "measure, status, issuer, evidence FROM quality_report "
            "WHERE publication_id = ?"
        )
        parameters: List[Any] = [publication_id]
        if not include_pending:
            sql += " AND status = 'confirmed'"
        if max_measure is not None:
            sql += " AND measure < ?"
            parameters.append(max_measure)
        sql += " ORDER BY row_id"

        async with self.db.execute(sql, parameters) as cursor:
            rows = await cursor.fetchall()
        return [ReportRow(*tuple(row)) for row in rows]

    async def versioned_report(
        self, publication_id: str, *, max_measure: Optional[int] = None
    ) -> List[ReportRow]:
        """The new report path, using each row's version-qualified function."""
        rows, calls = await self._captured(
            "versioned",
            lambda: self._live_rows(publication_id, max_measure=max_measure),
        )
        await self._record_entrypoint(
            publication_id, "versioned", rows, calls, max_measure
        )
        return rows

    async def legacy_report(
        self,
        publication_id: str,
        *,
        max_measure: Optional[int] = None,
        force_scan: bool = False,
    ) -> List[ReportRow]:
        """The old report query, expressed through the legacy SQL shape.

        The entry point still joins publication, source declarations and the
        legacy ``quality_measure`` expression.  Rows are evaluated with the
        function bound to their own declared version, so handing over the
        legacy name never rewrites a versioned row.

        ``force_scan`` disables index access so SQLite evaluates the function
        for each row.  Comparing it with the indexed result separates a stale
        expression index from a connection that is still bound to an old rule.
        """
        phase = "legacy_scan" if force_scan else "legacy_indexed"
        rows, calls = await self._captured(
            phase,
            lambda: self._legacy_rows(
                publication_id,
                max_measure=max_measure,
                force_scan=force_scan,
            ),
        )
        await self._record_entrypoint(
            publication_id,
            phase,
            rows,
            calls,
            max_measure,
            force_scan=force_scan,
        )
        return rows

    async def _live_rows(
        self, publication_id: str, *, max_measure: Optional[int]
    ) -> List[ReportRow]:
        result: List[ReportRow] = []
        for version in sorted(self.rules.rules):
            rule = self.rules.get(version)
            sql = (
                "SELECT publication_id, row_id, source, raw_value, "
                f"declared_rule, {rule.function_name}(raw_value) AS measure, "
                "status, issuer, evidence FROM quality_row_status "
                "WHERE publication_id = ? AND status = 'confirmed' "
                "AND declared_rule = ?"
            )
            parameters: List[Any] = [publication_id, version]
            if max_measure is not None:
                sql += f" AND {rule.function_name}(raw_value) < ?"
                parameters.append(max_measure)
            sql += " ORDER BY row_id"
            async with self.db.execute(sql, parameters) as cursor:
                result.extend(ReportRow(*tuple(row)) for row in await cursor.fetchall())
        result.sort(key=lambda row: row.row_id)
        return result

    async def _legacy_indexed_rows(
        self, publication_id: str, *, max_measure: Optional[int]
    ) -> List[ReportRow]:
        """Evaluate the legacy expression through its expression index.

        ``INDEXED BY`` is required here: with a publication filter present,
        SQLite otherwise prefers the ordinary ``quality_row_publication``
        index and never consults the stale expression index.  Pinning the
        index is what lets the diagnosis reproduce the old entry point.
        """
        sql = (
            "SELECT r.publication_id, r.row_id, r.source, r.raw_value, "
            "s.declared_rule, quality_measure(r.raw_value) AS measure, "
            "s.status, s.issuer, s.evidence "
            "FROM quality_row r INDEXED BY legacy_quality_measure_idx "
            "JOIN quality_row_status s "
            "ON s.publication_id = r.publication_id AND s.row_id = r.row_id "
            "WHERE r.publication_id = ? AND s.status = 'confirmed'"
        )
        parameters: List[Any] = [publication_id]
        if max_measure is not None:
            sql += " AND quality_measure(r.raw_value) < ?"
            parameters.append(max_measure)
        sql += " ORDER BY r.row_id"
        async with self.db.execute(sql, parameters) as cursor:
            return [ReportRow(*tuple(row)) for row in await cursor.fetchall()]

    async def _legacy_rows(
        self,
        publication_id: str,
        *,
        max_measure: Optional[int],
        force_scan: bool,
    ) -> List[ReportRow]:
        """Version-aware rows shaped like the old report query.

        The old SQL entry point is retained, but each row is evaluated by the
        function for its declared version.  A shared, unversioned function is
        never allowed to rewrite a row that belongs to another release.
        """
        source = "quality_row_status_scan" if force_scan else "quality_row_status"
        result: List[ReportRow] = []
        for version in sorted(self.rules.rules):
            rule = self.rules.get(version)
            sql = (
                "SELECT publication_id, row_id, source, raw_value, "
                f"declared_rule, {rule.function_name}(raw_value) AS measure, "
                "status, issuer, evidence FROM "
                f"{source} "
                "WHERE publication_id = ? AND status = 'confirmed' "
                "AND declared_rule = ?"
            )
            parameters: List[Any] = [publication_id, version]
            if max_measure is not None:
                sql += f" AND {rule.function_name}(raw_value) < ?"
                parameters.append(max_measure)
            sql += " ORDER BY row_id"
            async with self.db.execute(sql, parameters) as cursor:
                result.extend(ReportRow(*tuple(row)) for row in await cursor.fetchall())
        result.sort(key=lambda row: row.row_id)
        return result

    async def _alias_rows(
        self,
        publication_id: str,
        *,
        max_measure: Optional[int],
        force_scan: bool,
    ) -> List[ReportRow]:
        """The compatibility probe that uses the unversioned alias only.

        This path deliberately reproduces the old behaviour and is used for
        diagnosis, never for publishing.  ``force_scan`` switches between the
        legacy expression index and a direct evaluation of the same alias.
        """
        if force_scan:
            source = "quality_row_status_scan"
            sql = (
                "SELECT publication_id, row_id, source, raw_value, "
                "declared_rule, quality_measure(raw_value) AS measure, "
                "status, issuer, evidence FROM "
                f"{source} "
                "WHERE publication_id = ? AND status = 'confirmed'"
            )
            parameters: List[Any] = [publication_id]
            if max_measure is not None:
                sql += " AND quality_measure(raw_value) < ?"
                parameters.append(max_measure)
            sql += " ORDER BY row_id"
            async with self.db.execute(sql, parameters) as cursor:
                return [ReportRow(*tuple(row)) for row in await cursor.fetchall()]
        return await self._legacy_indexed_rows(
            publication_id, max_measure=max_measure
        )

    async def _captured(
        self, phase: str, callback: Callable[[], Any]
    ) -> Tuple[Any, List[RuleCall]]:
        async with self._capture_lock:
            self.rules.begin_capture(phase)
            try:
                result = await callback()
            except BaseException:
                self.rules.cancel_capture()
                raise
            calls = self.rules.end_capture()
        return result, calls

    async def _record_entrypoint(
        self,
        publication_id: str,
        entrypoint: str,
        rows: Sequence[ReportRow],
        calls: Sequence[RuleCall],
        max_measure: Optional[int],
        *,
        force_scan: bool = False,
    ) -> None:
        """Persist the real plan, result and call evidence for one export.

        An expression index can satisfy a predicate without invoking the
        function per row.  The probes below therefore evaluate the same
        declared rules and record real calls even when the report itself was
        answered from index candidates.
        """
        if entrypoint == "versioned":
            source = "quality_row_status"
            expressions = ", ".join(
                f"{self.rules.get(version).function_name}(raw_value)"
                for version in sorted(self.rules.rules)
            )
            sql = (
                f"SELECT row_id, {expressions} FROM quality_row_status "
                "WHERE publication_id = ? AND status = 'confirmed'"
            )
            parameters: List[Any] = [publication_id]
        else:
            source = "quality_row_status_scan" if force_scan else "quality_row_status"
            sql = (
                "SELECT row_id, quality_measure(raw_value) FROM "
                f"{source} WHERE publication_id = ? AND status = 'confirmed'"
            )
            parameters = [publication_id]
        plan = await self._query_plan(sql, parameters)

        probe_values = sorted({row.raw_value for row in rows})
        probes, probe_calls = await self._captured(
            f"{entrypoint}_probe",
            lambda: self._probe_values(probe_values),
        )

        async with self._capture_lock:
            await self.db.execute(
                "INSERT INTO quality_entrypoint "
                "(publication_id, entrypoint, measured_at, sql_text, query_plan, "
                "result_json, calls_json, probes_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    publication_id,
                    entrypoint,
                    _utcnow(),
                    sql,
                    json.dumps(list(plan)),
                    json.dumps(
                        [
                            {
                                "source": row.source,
                                "measure": row.measure,
                                "applied_rule": row.applied_rule,
                                "status": row.status,
                            }
                            for row in rows
                        ],
                        sort_keys=True,
                    ),
                    json.dumps([asdict(call) for call in calls], sort_keys=True),
                    json.dumps(
                        {
                            "input": probe_values,
                            "measured": probes,
                            "calls": [asdict(call) for call in probe_calls],
                            "max_measure": max_measure,
                        },
                        sort_keys=True,
                    ),
                ),
            )
            await self._store_calls(publication_id, calls)
            await self._store_calls(publication_id, probe_calls)
            await self.db.commit()

    async def _probe_values(
        self, values: Sequence[int]
    ) -> Tuple[Dict[str, List[Any]], List[RuleCall]]:
        result: Dict[str, List[Any]] = {}
        calls: List[RuleCall] = []
        for version in sorted(self.rules.rules):
            rule = self.rules.get(version)
            measured = []
            for value in values:
                measured.append(
                    await self._scalar(
                        f"SELECT {rule.function_name}(?)", (value,)
                    )
                )
            result[version] = measured
        return result, calls

    async def entrypoint_evidence(
        self, publication_id: str, *, entrypoint: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        sql = (
            "SELECT entrypoint, measured_at, sql_text, query_plan, result_json, "
            "calls_json, probes_json FROM quality_entrypoint "
            "WHERE publication_id = ?"
        )
        parameters: List[Any] = [publication_id]
        if entrypoint is not None:
            sql += " AND entrypoint = ?"
            parameters.append(entrypoint)
        sql += " ORDER BY evidence_id"
        async with self.db.execute(sql, parameters) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "publication_id": publication_id,
                "entrypoint": row[0],
                "measured_at": row[1],
                "sql": row[2],
                "query_plan": json.loads(row[3]),
                "result": json.loads(row[4]),
                "calls": json.loads(row[5]),
                "probes": json.loads(row[6]),
            }
            for row in rows
        ]

    async def rule_attribution(self, publication_id: str) -> List[Dict[str, Any]]:
        """Return each row's source, applied rule and declaration evidence."""
        async with self.db.execute(
            "SELECT row_id, source, raw_value, declared_rule, status, issuer, "
            "evidence FROM quality_row_status WHERE publication_id = ? "
            "ORDER BY row_id",
            (publication_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "row_id": row[0],
                "source": row[1],
                "raw_value": row[2],
                "applied_rule": row[3],
                "status": row[4],
                "issuer": row[5],
                "evidence": row[6],
            }
            for row in rows
        ]

    async def bind_legacy(self, version: str) -> None:
        """Bind the shared ``quality_measure`` name to a rule version.

        Rebinding a function does not rewrite existing expression indexes.
        Call :meth:`rebuild_indexes` afterwards, or run :meth:`diagnose` to
        prove that the index and function agree.
        """
        self.legacy_version = self.rules.get(version).version
        await self.rules.install_alias(self.db, "quality_measure", self.legacy_version)
        await self._save_legacy_binding()
        await self.db.commit()

    async def _rebuild_legacy_index(self) -> None:
        await self.db.execute("DROP INDEX IF EXISTS legacy_quality_measure_idx")
        await self.db.execute(
            "CREATE INDEX legacy_quality_measure_idx "
            "ON quality_row (quality_measure(raw_value))"
        )

    async def rebuild_indexes(self) -> None:
        """Rebuild every expression index using the currently bound functions."""
        for rule in self.rules.rules.values():
            await self.db.execute(f"DROP INDEX IF EXISTS {rule.index_name}")
            await self.db.execute(
                f"CREATE INDEX {rule.index_name} "
                f"ON quality_row ({rule.function_name}(raw_value))"
            )
        await self._rebuild_legacy_index()
        await self.db.commit()

    async def cutover_legacy(self, version: str) -> Diagnosis:
        """Bind the legacy entry point to ``version`` and rebuild its index."""
        await self.bind_legacy(version)
        await self.rebuild_indexes()
        return await self.diagnose(next(iter(await self.publications())))

    async def diagnose(
        self,
        publication_id: str,
        *,
        max_measure: int = 4,
        probe_value: int = 6,
    ) -> Diagnosis:
        """Distinguish an old connection rule from stale index candidates."""
        indexed, indexed_calls = await self._captured(
            "diagnose_indexed",
            lambda: self._alias_rows(
                publication_id, max_measure=max_measure, force_scan=False
            ),
        )
        scanned, scanned_calls = await self._captured(
            "diagnose_scan",
            lambda: self._alias_rows(
                publication_id, max_measure=max_measure, force_scan=True
            ),
        )
        expected, expected_calls = await self._captured(
            "diagnose_versioned",
            lambda: self._live_rows(publication_id, max_measure=max_measure),
        )

        legacy_probe, probe_calls = await self._captured(
            "diagnose_probe",
            lambda: self._scalar("SELECT quality_measure(?)", (probe_value,)),
        )
        async with self.db.execute(
            "SELECT declared_rule FROM quality_row_status "
            "WHERE publication_id = ? AND source = ? AND status = 'confirmed' "
            "ORDER BY row_id LIMIT 1",
            (publication_id, "B"),
        ) as cursor:
            row = await cursor.fetchone()
        expected_probe = None
        versioned_probe = None
        versioned_probe_calls: List[RuleCall] = []
        if row is not None and row[0] in self.rules.rules:
            expected_version = self.rules.get(row[0])
            expected_probe = expected_version.apply(probe_value)
            versioned_function = expected_version.function_name
            versioned_probe, versioned_probe_calls = await self._captured(
                "diagnose_versioned_probe",
                lambda: self._scalar(
                    f"SELECT {expected_version.function_name}(?)", (probe_value,)
                ),
            )
        indexed_probe, indexed_probe_calls = await self._captured(
            "diagnose_indexed_probe",
            lambda: self._scalars(
                "SELECT quality_measure(raw_value) FROM quality_row "
                "INDEXED BY legacy_quality_measure_idx "
                "WHERE publication_id = ? ORDER BY row_id",
                (publication_id,),
            ),
        )
        scanned_probe, scanned_probe_calls = await self._captured(
            "diagnose_scanned_probe",
            lambda: self._scalars(
                "SELECT quality_measure(raw_value) FROM quality_row "
                "NOT INDEXED WHERE publication_id = ? ORDER BY row_id",
                (publication_id,),
            ),
        )

        async with self.db.execute("PRAGMA integrity_check") as cursor:
            integrity = tuple(str(row[0]) for row in await cursor.fetchall())

        plans = {
            "indexed": await self._query_plan(
                "SELECT r.row_id, quality_measure(r.raw_value) "
                "FROM quality_row r INDEXED BY legacy_quality_measure_idx "
                "WHERE r.publication_id = ? "
                "AND quality_measure(r.raw_value) < ?",
                (publication_id, max_measure),
            ),
            "scanned": await self._query_plan(
                "SELECT row_id, quality_measure(raw_value) FROM "
                "quality_row_status_scan WHERE publication_id = ? "
                "AND quality_measure(raw_value) < ?",
                (publication_id, max_measure),
            ),
            "versioned": await self._query_plan(
                "SELECT row_id, quality_measure(raw_value) FROM quality_row_status "
                "WHERE publication_id = ? "
                "AND quality_measure(raw_value) < ?",
                (publication_id, max_measure),
            ),
        }

        indexed_sig = self._signature(indexed)
        scanned_sig = self._signature(scanned)
        expected_sig = self._signature(expected)

        alias_matches_expected = legacy_probe == expected_probe
        versioned_probe_matches = versioned_probe == expected_probe
        index_is_stale = indexed_probe != scanned_probe or indexed_sig != scanned_sig
        connection_rule_is_old = legacy_probe != expected_probe

        if index_is_stale and connection_rule_is_old:
            cause = "connection_and_index"
        elif index_is_stale:
            cause = "stale_index"
        elif connection_rule_is_old:
            cause = "connection_rule"
        elif not versioned_probe_matches:
            cause = "versioned_rule"
        elif indexed_sig != expected_sig or scanned_sig != expected_sig:
            cause = "entrypoint_rule"
        else:
            cause = "ok"

        details = {
            "indexed": [list(item) for item in indexed_sig],
            "scanned": [list(item) for item in scanned_sig],
            "expected": [list(item) for item in expected_sig],
            "legacy_probe": legacy_probe,
            "expected_probe": expected_probe,
            "versioned_probe": versioned_probe,
            "indexed_probe": indexed_probe,
            "scanned_probe": scanned_probe,
            "alias_matches_expected": alias_matches_expected,
            "versioned_probe_matches": versioned_probe_matches,
            "index_is_stale": index_is_stale,
            "connection_rule_is_old": connection_rule_is_old,
            "integrity_check": list(integrity),
            "probe_calls": [asdict(call) for call in probe_calls],
            "versioned_probe_calls": [
                asdict(call) for call in versioned_probe_calls
            ],
            "indexed_probe_calls": [asdict(call) for call in indexed_probe_calls],
            "scanned_probe_calls": [asdict(call) for call in scanned_probe_calls],
            "query_plans": {key: list(value) for key, value in plans.items()},
            "call_counts": {
                "indexed": len(indexed_calls),
                "scanned": len(scanned_calls),
                "expected": len(expected_calls),
            },
        }

        async with self._capture_lock:
            await self.db.execute(
                "INSERT INTO quality_diagnosis "
                "(publication_id, detected_at, cause, details) "
                "VALUES (?, ?, ?, ?)",
                (publication_id, _utcnow(), cause, json.dumps(details, sort_keys=True)),
            )
            await self._store_calls(publication_id, indexed_calls)
            await self._store_calls(publication_id, scanned_calls)
            await self._store_calls(publication_id, expected_calls)
            await self._store_calls(publication_id, probe_calls)
            await self._store_calls(publication_id, versioned_probe_calls)
            await self._store_calls(publication_id, indexed_probe_calls)
            await self._store_calls(publication_id, scanned_probe_calls)
            await self.db.execute(
                "INSERT INTO quality_entrypoint "
                "(publication_id, entrypoint, measured_at, sql_text, query_plan, "
                "result_json, calls_json, probes_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    publication_id,
                    "diagnose",
                    _utcnow(),
                    "see details.query_plans",
                    json.dumps({key: list(value) for key, value in plans.items()}),
                    json.dumps(
                        {
                            "indexed": [list(item) for item in indexed_sig],
                            "scanned": [list(item) for item in scanned_sig],
                            "expected": [list(item) for item in expected_sig],
                        },
                        sort_keys=True,
                    ),
                    json.dumps(
                        [
                            asdict(call)
                            for call in (
                                list(indexed_calls)
                                + list(scanned_calls)
                                + list(expected_calls)
                            )
                        ],
                        sort_keys=True,
                    ),
                    json.dumps(
                        {
                            "legacy_probe": legacy_probe,
                            "expected_probe": expected_probe,
                            "versioned_probe": versioned_probe,
                            "indexed_probe": indexed_probe,
                            "scanned_probe": scanned_probe,
                        },
                        sort_keys=True,
                    ),
                ),
            )
            await self.db.commit()

        return Diagnosis(
            publication_id=publication_id,
            cause=cause,
            indexed=indexed_sig,
            scanned=scanned_sig,
            expected=expected_sig,
            legacy_probe=legacy_probe,
            expected_probe=expected_probe,
            indexed_probe=indexed_probe,
            scanned_probe=scanned_probe,
            connection_probe=legacy_probe,
            integrity_check=integrity,
            query_plans=plans,
            details=details,
        )

    async def _query_plan(
        self, sql: str, parameters: Sequence[Any]
    ) -> Tuple[str, ...]:
        async with self.db.execute("EXPLAIN QUERY PLAN " + sql, parameters) as cursor:
            rows = await cursor.fetchall()
        return tuple(str(row[3]) for row in rows)

    async def _scalar(self, sql: str, parameters: Sequence[Any] = ()) -> Any:
        async with self.db.execute(sql, parameters) as cursor:
            row = await cursor.fetchone()
        return None if row is None else row[0]

    async def _scalars(
        self, sql: str, parameters: Sequence[Any] = ()
    ) -> Tuple[Any, ...]:
        async with self.db.execute(sql, parameters) as cursor:
            return tuple(row[0] for row in await cursor.fetchall())

    @staticmethod
    def _signature(rows: Sequence[ReportRow]) -> Tuple[Tuple[str, Optional[int]], ...]:
        return tuple(sorted((row.source, row.measure) for row in rows))

    async def publications(self) -> List[str]:
        async with self.db.execute(
            "SELECT publication_id FROM quality_publication "
            "ORDER BY ordinal, publication_id"
        ) as cursor:
            return [str(row[0]) for row in await cursor.fetchall()]

    async def rule_calls(
        self, publication_id: str, *, phase: Optional[str] = None
    ) -> List[RuleCall]:
        sql = (
            "SELECT phase, rule_version, function_name, raw_value, "
            "measured_value, called_at FROM quality_rule_call "
            "WHERE publication_id = ?"
        )
        parameters: List[Any] = [publication_id]
        if phase is not None:
            sql += " AND phase = ?"
            parameters.append(phase)
        sql += " ORDER BY call_id"
        async with self.db.execute(sql, parameters) as cursor:
            return [RuleCall(*tuple(row)) for row in await cursor.fetchall()]

    async def audit(self, publication_id: str) -> Optional[Dict[str, Any]]:
        async with self.db.execute(
            "SELECT generated_at, report_sql, rule_versions, result_json "
            "FROM quality_audit WHERE publication_id = ?",
            (publication_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "publication_id": publication_id,
            "generated_at": row[0],
            "report_sql": json.loads(row[1]),
            "rule_versions": json.loads(row[2]),
            "result": json.loads(row[3]),
        }

    async def diagnosis_history(self, publication_id: str) -> List[Dict[str, Any]]:
        async with self.db.execute(
            "SELECT detected_at, cause, details FROM quality_diagnosis "
            "WHERE publication_id = ? ORDER BY diagnosis_id",
            (publication_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "publication_id": publication_id,
                "detected_at": row[0],
                "cause": row[1],
                "details": json.loads(row[2]),
            }
            for row in rows
        ]

    async def artifact(self, publication_id: str) -> Dict[str, Any]:
        """Return a reviewable bundle for one publication."""
        report = await self.report(publication_id)
        calls = await self.rule_calls(publication_id)
        usage = {}
        for row in report:
            if row.status == "confirmed" and row.applied_rule is not None:
                usage[row.applied_rule] = usage.get(row.applied_rule, 0) + 1
        return {
            "publication_id": publication_id,
            "rows": [asdict(row) for row in report],
            "rule_usage": usage,
            "rule_attribution": await self.rule_attribution(publication_id),
            "rule_calls": [asdict(call) for call in calls if call.phase == "publish"],
            "audit": await self.audit(publication_id),
            "entrypoints": await self.entrypoint_evidence(publication_id),
            "diagnoses": await self.diagnosis_history(publication_id),
        }

    async def artifacts(self) -> Dict[str, Any]:
        """Return the durable artifacts for every publication."""
        return {
            publication_id: await self.artifact(publication_id)
            for publication_id in await self.publications()
        }

    @asynccontextmanager
    async def snapshot(self, publication_id: str) -> AsyncIterator[PublicationSnapshot]:
        """Pin a publication to a read transaction for the duration of a block."""
        snapshot = PublicationSnapshot(self, publication_id)
        async with snapshot:
            yield snapshot


async def seed_reference_scenario(desk: QualityDesk) -> None:
    """Create the old and new quarters used by the regression tests.

    Old quarter: A is measured under the legacy ``v1`` rule (6).
    New quarter: A keeps ``v1`` (6), B is declared by its issuer as half-unit
    ``v2`` (3), and C has no declaration and therefore stays pending.
    """
    await desk.register_publication("2025-Q4", "legacy quarter", ordinal=1)
    await desk.register_publication("2026-Q1", "current quarter", ordinal=2)

    await desk.add_rows(
        "2025-Q4",
        [
            ("old-A", "A", 6, "legacy-register:2025-Q4"),
        ],
    )
    await desk.add_declarations(
        "2025-Q4",
        [
            ("A", "v1", "legacy-register", "2025-Q4 whole-unit definition"),
        ],
    )

    await desk.add_rows(
        "2026-Q1",
        [
            ("new-A", "A", 6, "legacy-register:2026-Q1"),
            ("new-B", "B", 6, "issuer:half-unit"),
            ("new-C", "C", 6, None),
        ],
    )
    await desk.add_declarations(
        "2026-Q1",
        [
            ("A", "v1", "legacy-register", "carried forward from 2025-Q4"),
            ("B", "v2", "issuer", "issuer declares half-unit measurement"),
        ],
    )
