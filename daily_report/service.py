from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meter_count (
    count_id TEXT PRIMARY KEY,
    report_key TEXT NOT NULL,
    report_date TEXT NOT NULL,
    shift TEXT NOT NULL DEFAULT 'day',
    group_code TEXT NOT NULL,
    device_code TEXT NOT NULL,
    device_name TEXT,
    account_no TEXT,
    scope_code TEXT NOT NULL,
    reading_text TEXT,
    usage_text TEXT NOT NULL,
    usage_unit TEXT NOT NULL DEFAULT 'kwh',
    source_document_no TEXT,
    issued_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'issued'
        CHECK (status IN ('issued', 'corrected', 'superseded')),
    correction_of_count_id TEXT REFERENCES meter_count(count_id),
    attribution_revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_meter_report_group
    ON meter_count(report_key, report_date, shift, group_code, issued_at);

CREATE TABLE IF NOT EXISTS quality_conclusion (
    quality_id TEXT PRIMARY KEY,
    group_code TEXT NOT NULL,
    device_code TEXT NOT NULL,
    scope_code TEXT NOT NULL,
    covered_scopes_json TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'effective'
        CHECK (status IN ('effective', 'superseded', 'revoked')),
    source_document_no TEXT,
    inspected_at TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quality_group_status
    ON quality_conclusion(group_code, status, version);

CREATE TABLE IF NOT EXISTS display_dictionary (
    dict_key TEXT NOT NULL,
    locale TEXT NOT NULL DEFAULT 'zh-CN',
    version INTEGER NOT NULL,
    label TEXT NOT NULL,
    format TEXT,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'retired')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (dict_key, locale, version)
);

CREATE INDEX IF NOT EXISTS idx_dictionary_current
    ON display_dictionary(dict_key, locale, version);

CREATE TABLE IF NOT EXISTS calculation (
    calculation_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subject_key TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL,
    result_json TEXT NOT NULL,
    actual_computation INTEGER NOT NULL DEFAULT 1,
    reused_calculation_id TEXT REFERENCES calculation(calculation_id),
    created_at TEXT NOT NULL,
    UNIQUE (kind, subject_key, input_fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_calculation_subject
    ON calculation(kind, subject_key);

CREATE TABLE IF NOT EXISTS report_version (
    report_version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('candidate', 'blocked', 'published')),
    request_id TEXT UNIQUE,
    idempotency_key TEXT UNIQUE,
    report_date TEXT NOT NULL,
    shift TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    duty_officer TEXT,
    input_fingerprint TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    published_at TEXT,
    previous_version_id INTEGER REFERENCES report_version(report_version_id),
    UNIQUE (report_key, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_report_published_version
    ON report_version(report_key, version) WHERE status = 'published';

CREATE TABLE IF NOT EXISTS report_entry (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_version_id INTEGER NOT NULL
        REFERENCES report_version(report_version_id) ON DELETE CASCADE,
    section TEXT NOT NULL,
    device_code TEXT,
    entry_key TEXT NOT NULL,
    row_seq INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    basis_json TEXT NOT NULL,
    UNIQUE (report_version_id, entry_key)
);

CREATE INDEX IF NOT EXISTS idx_report_entry_version
    ON report_entry(report_version_id, row_seq);

CREATE TABLE IF NOT EXISTS report_adoption (
    adoption_id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_version_id INTEGER NOT NULL
        REFERENCES report_version(report_version_id) ON DELETE CASCADE,
    entry_key TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_version INTEGER,
    calculation_id TEXT,
    UNIQUE (report_version_id, entry_key, source_kind, source_id)
);

CREATE INDEX IF NOT EXISTS idx_adoption_source
    ON report_adoption(source_kind, source_id);

CREATE TABLE IF NOT EXISTS publish_request (
    request_id TEXT PRIMARY KEY,
    report_key TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL
        CHECK (status IN ('accepted', 'published', 'blocked', 'failed')),
    report_version_id INTEGER REFERENCES report_version(report_version_id),
    response_json TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
"""


class DailyReportError(Exception):
    """Base class for daily report domain errors."""


class ReportNotFound(DailyReportError):
    """Raised when a published report version does not exist."""


class ReportDependencyNotReady(DailyReportError):
    """Raised when a whole report edition cannot be assembled."""

    def __init__(self, plan: Mapping[str, Any]):
        self.plan = dict(plan)
        blocker_count = len(plan.get("blockers", []))
        super().__init__(f"daily report dependencies are not ready: {blocker_count} blocker(s)")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_amount(value: Any) -> str:
    if value is None:
        raise ValueError("amount must not be None")
    if isinstance(value, Decimal):
        amount = value
    else:
        try:
            amount = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal amount: {value!r}") from exc
    if not amount.is_finite():
        raise ValueError(f"amount must be finite: {value!r}")
    return format(amount, "f")


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json_dumps(value).encode("utf-8")).hexdigest()


def parse_time(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def time_covers(valid_from: Any, valid_to: Any, effective_at: Any) -> bool:
    effective = parse_time(effective_at)
    starts = parse_time(valid_from)
    ends = parse_time(valid_to)
    if effective is None:
        return True
    if starts is not None and effective < starts:
        return False
    if ends is not None and effective > ends:
        return False
    return True


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class DailyReportService:
    """Persistent, transactional versioned daily-report merger."""

    def __init__(
        self,
        db_path: str | Any = "daily_report.sqlite3",
        *,
        clock: Any = None,
    ) -> None:
        self.db_path = str(db_path)
        self._clock = clock or utc_now_iso
        self._conn = sqlite3.connect(
            self.db_path,
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.executescript(SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
            ("dataset_version", "GSB1109-PERSONAL-63096-v1"),
        )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> DailyReportService:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def now(self) -> str:
        value = self._clock()
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return str(value)

    @contextmanager
    def _transaction(self):
        connection = self._conn
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        else:
            connection.execute("COMMIT")

    def record_meter_count(
        self,
        *,
        count_id: str,
        report_key: str,
        report_date: str,
        group_code: str,
        device_code: str,
        usage: Any,
        scope_code: str,
        shift: str = "day",
        device_name: str | None = None,
        account_no: str | None = None,
        reading: Any = None,
        usage_unit: str = "kwh",
        source_document_no: str | None = None,
        issued_at: str | None = None,
        status: str = "issued",
        correction_of_count_id: str | None = None,
        attribution_revision: int = 1,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        usage_text = canonical_amount(usage)
        issued_at_value = issued_at or self.now()
        created_at_value = created_at or self.now()
        reading_text = None if reading is None else canonical_amount(reading)
        try:
            self._conn.execute(
                """
                INSERT INTO meter_count (
                    count_id, report_key, report_date, shift, group_code, device_code,
                    device_name, account_no, scope_code, reading_text, usage_text,
                    usage_unit, source_document_no, issued_at, status,
                    correction_of_count_id, attribution_revision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    count_id,
                    report_key,
                    report_date,
                    shift,
                    group_code,
                    device_code,
                    device_name,
                    account_no,
                    scope_code,
                    reading_text,
                    usage_text,
                    usage_unit,
                    source_document_no,
                    issued_at_value,
                    status,
                    correction_of_count_id,
                    attribution_revision,
                    created_at_value,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DailyReportError(f"meter count already exists: {count_id}") from exc
        result = self.get_meter_count(count_id)
        assert result is not None
        return result

    def record_quality_conclusion(
        self,
        *,
        quality_id: str,
        group_code: str,
        device_code: str,
        scope_code: str,
        conclusion: str,
        inspected_at: str,
        covered_scopes: Sequence[str] | str | None = None,
        status: str = "effective",
        source_document_no: str | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        version: int = 1,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        if covered_scopes is None:
            scopes = [scope_code]
        elif isinstance(covered_scopes, str):
            scopes = [covered_scopes]
        else:
            scopes = list(covered_scopes)
        if scope_code not in scopes:
            scopes.append(scope_code)
        created_at_value = created_at or self.now()
        valid_from_value = valid_from or inspected_at
        try:
            self._conn.execute(
                """
                INSERT INTO quality_conclusion (
                    quality_id, group_code, device_code, scope_code,
                    covered_scopes_json, conclusion, status, source_document_no,
                    inspected_at, valid_from, valid_to, version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    quality_id,
                    group_code,
                    device_code,
                    scope_code,
                    json_dumps(scopes),
                    conclusion,
                    status,
                    source_document_no,
                    inspected_at,
                    valid_from_value,
                    valid_to,
                    version,
                    created_at_value,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DailyReportError(f"quality conclusion already exists: {quality_id}") from exc
        result = self.get_quality_conclusion(quality_id)
        assert result is not None
        return result

    def upsert_dictionary_entry(
        self,
        dict_key: str,
        label: str,
        *,
        locale: str = "zh-CN",
        version: int = 1,
        format: str | None = None,
        status: str = "active",
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        updated_at_value = updated_at or self.now()
        self._conn.execute(
            """
            INSERT INTO display_dictionary (
                dict_key, locale, version, label, format, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dict_key, locale, version) DO UPDATE SET
                label = excluded.label,
                format = excluded.format,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (dict_key, locale, version, label, format, status, updated_at_value),
        )
        result = self.get_dictionary_entry(dict_key, locale=locale, version=version)
        assert result is not None
        return result

    def get_meter_count(self, count_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM meter_count WHERE count_id = ?", (count_id,)
        ).fetchone()
        data = _row_to_dict(row)
        if data is None:
            return None
        usage_text = data.pop("usage_text")
        reading_text = data.pop("reading_text")
        data["usage"] = {"value": usage_text, "unit": data["usage_unit"]}
        data["reading"] = None if reading_text is None else {"value": reading_text}
        data["publication"] = self._source_publication("meter_count", count_id)
        return data

    def list_meter_counts(
        self,
        *,
        report_key: str | None = None,
        group_code: str | None = None,
        include_unpublished: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if report_key is not None:
            clauses.append("report_key = ?")
            params.append(report_key)
        if group_code is not None:
            clauses.append("group_code = ?")
            params.append(group_code)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT count_id FROM meter_count {where} ORDER BY issued_at, count_id",
            params,
        ).fetchall()
        result = [self.get_meter_count(row["count_id"]) for row in rows]
        return [
            item
            for item in result
            if item is not None
            and (include_unpublished or item["publication"]["state"] == "published")
        ]

    def get_quality_conclusion(self, quality_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM quality_conclusion WHERE quality_id = ?", (quality_id,)
        ).fetchone()
        data = _row_to_dict(row)
        if data is None:
            return None
        data["covered_scopes"] = json.loads(data.pop("covered_scopes_json"))
        data["publication"] = self._source_publication("quality_conclusion", quality_id)
        return data

    def get_dictionary_entry(
        self,
        dict_key: str,
        *,
        locale: str = "zh-CN",
        version: int | None = None,
    ) -> dict[str, Any] | None:
        if version is None:
            row = self._conn.execute(
                """
                SELECT * FROM display_dictionary
                WHERE dict_key = ? AND locale = ? AND status = 'active'
                ORDER BY version DESC LIMIT 1
                """,
                (dict_key, locale),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT * FROM display_dictionary
                WHERE dict_key = ? AND locale = ? AND version = ?
                """,
                (dict_key, locale, version),
            ).fetchone()
        return _row_to_dict(row)

    def current_dictionary(self, locale: str = "zh-CN") -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT d.*
            FROM display_dictionary d
            JOIN (
                SELECT dict_key, locale, MAX(version) AS max_version
                FROM display_dictionary
                WHERE locale = ? AND status = 'active'
                GROUP BY dict_key, locale
            ) current
              ON current.dict_key = d.dict_key
             AND current.locale = d.locale
             AND current.max_version = d.version
            WHERE d.locale = ? AND d.status = 'active'
            """,
            (locale, locale),
        ).fetchall()
        return {row["dict_key"]: dict(row) for row in rows}

    def _source_publication(self, source_kind: str, source_id: str) -> dict[str, Any]:
        rows = self._conn.execute(
            """
            SELECT rv.report_key, rv.version, rv.published_at,
                   ra.entry_key, ra.calculation_id
            FROM report_adoption ra
            JOIN report_version rv ON rv.report_version_id = ra.report_version_id
            WHERE ra.source_kind = ? AND ra.source_id = ?
              AND rv.status = 'published'
            ORDER BY rv.version
            """,
            (source_kind, source_id),
        ).fetchall()
        versions = [dict(row) for row in rows]
        return {
            "state": "published" if versions else "unpublished",
            "published": bool(versions),
            "versions": versions,
        }

    def calculation_counts(self, kind: str | None = None) -> dict[str, Any]:
        clauses = ""
        params: list[Any] = []
        if kind is not None:
            clauses = "WHERE kind = ?"
            params.append(kind)
        rows = self._conn.execute(
            f"SELECT kind, subject_key, COUNT(*) AS count FROM calculation {clauses} "
            "GROUP BY kind, subject_key ORDER BY kind, subject_key",
            params,
        ).fetchall()
        events = self._conn.execute(
            "SELECT calculation_id, kind, subject_key, actual_computation, "
            "reused_calculation_id, created_at FROM calculation ORDER BY created_at, calculation_id"
        ).fetchall()
        return {
            "total_actual_calculations": self._conn.execute(
                "SELECT COUNT(*) AS count FROM calculation"
            ).fetchone()["count"],
            "groups": [dict(row) for row in rows],
            "events": [dict(row) for row in events],
        }

    def _select_meter_count(
        self,
        *,
        report_key: str,
        report_date: str,
        shift: str,
        group_code: str,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM meter_count
            WHERE report_key = ? AND report_date = ? AND shift = ?
              AND group_code = ? AND status IN ('issued', 'corrected')
            ORDER BY issued_at DESC, attribution_revision DESC, count_id DESC
            LIMIT 1
            """,
            (report_key, report_date, shift, group_code),
        ).fetchone()
        return _row_to_dict(row)

    def _select_quality(
        self,
        *,
        group_code: str,
        scope_code: str,
        effective_at: str,
    ) -> dict[str, Any] | None:
        rows = self._conn.execute(
            """
            SELECT * FROM quality_conclusion
            WHERE group_code = ? AND status = 'effective'
            ORDER BY version DESC, inspected_at DESC, quality_id DESC
            """,
            (group_code,),
        ).fetchall()
        for row in rows:
            quality = dict(row)
            scopes = json.loads(quality["covered_scopes_json"])
            if scope_code in scopes and time_covers(
                quality["valid_from"], quality["valid_to"], effective_at
            ):
                return quality
        return None

    def build_plan(
        self,
        *,
        report_key: str,
        report_date: str,
        device_codes: Sequence[str],
        shift: str = "day",
        effective_at: str | None = None,
        locale: str = "zh-CN",
    ) -> dict[str, Any]:
        effective_at_value = effective_at or self.now()
        groups = list(dict.fromkeys(device_codes))
        required_keys = {"report:title"}
        device_plans: list[dict[str, Any]] = []
        blockers: list[dict[str, Any]] = []

        for group_code in groups:
            meter = self._select_meter_count(
                report_key=report_key,
                report_date=report_date,
                shift=shift,
                group_code=group_code,
            )
            if meter is None:
                blockers.append(
                    {
                        "code": f"meter_count_missing:{group_code}",
                        "group_code": group_code,
                        "message": f"no issued meter count for device group {group_code}",
                    }
                )
                device_plans.append(
                    {
                        "group_code": group_code,
                        "ready": False,
                        "meter_count_id": None,
                        "quality_id": None,
                    }
                )
                continue

            required_keys.add(f"device:{group_code}")
            usage_unit = meter["usage_unit"]
            required_keys.add(f"unit:{usage_unit}")
            quality = self._select_quality(
                group_code=group_code,
                scope_code=meter["scope_code"],
                effective_at=effective_at_value,
            )
            if quality is None:
                candidates = self._conn.execute(
                    """
                    SELECT quality_id, scope_code, covered_scopes_json,
                           valid_from, valid_to, status, version
                    FROM quality_conclusion
                    WHERE group_code = ?
                    ORDER BY version DESC, inspected_at DESC
                    """,
                    (group_code,),
                ).fetchall()
                available = [
                    {
                        "quality_id": row["quality_id"],
                        "scope_code": row["scope_code"],
                        "covered_scopes": json.loads(row["covered_scopes_json"]),
                        "status": row["status"],
                        "version": row["version"],
                        "time_valid": time_covers(
                            row["valid_from"], row["valid_to"], effective_at_value
                        ),
                    }
                    for row in candidates
                ]
                if not candidates:
                    code = f"quality_conclusion_missing:{group_code}"
                    message = f"no quality conclusion for device group {group_code}"
                else:
                    code = f"quality_scope_not_covered:{group_code}"
                    message = (
                        f"effective quality does not cover scope {meter['scope_code']} "
                        f"for device group {group_code}"
                    )
                blockers.append(
                    {
                        "code": code,
                        "group_code": group_code,
                        "message": message,
                        "required_scope": meter["scope_code"],
                        "available_quality": available,
                    }
                )
                device_plans.append(
                    {
                        "group_code": group_code,
                        "ready": False,
                        "meter_count_id": meter["count_id"],
                        "attribution_device_code": meter["device_code"],
                        "required_scope": meter["scope_code"],
                        "quality_id": None,
                    }
                )
                continue

            required_keys.add(f"quality:{quality['conclusion']}")
            device_plans.append(
                {
                    "group_code": group_code,
                    "ready": True,
                    "meter_count_id": meter["count_id"],
                    "attribution_device_code": meter["device_code"],
                    "account_no": meter["account_no"],
                    "scope_code": meter["scope_code"],
                    "usage_value": canonical_amount(meter["usage_text"]),
                    "usage_unit": meter["usage_unit"],
                    "quality_id": quality["quality_id"],
                    "quality_version": quality["version"],
                    "conclusion": quality["conclusion"],
                    "covered_scopes": json.loads(quality["covered_scopes_json"]),
                }
            )

        dictionary = self.current_dictionary(locale)
        missing_keys = sorted(key for key in required_keys if key not in dictionary)
        for dict_key in missing_keys:
            blockers.append(
                {
                    "code": f"display_dictionary_missing:{dict_key}",
                    "message": f"display dictionary entry is missing: {dict_key}",
                    "dict_key": dict_key,
                    "locale": locale,
                }
            )

        return {
            "ok": not blockers,
            "status": "ready" if not blockers else "blocked",
            "report_key": report_key,
            "report_date": report_date,
            "shift": shift,
            "effective_at": effective_at_value,
            "locale": locale,
            "device_codes": groups,
            "devices": device_plans,
            "dictionary": {
                "locale": locale,
                "release_version": max(
                    (entry["version"] for entry in dictionary.values()), default=0
                ),
                "required_keys": sorted(required_keys),
                "missing_keys": missing_keys,
            },
            "blockers": blockers,
        }

    def _calculation(
        self,
        *,
        kind: str,
        subject_key: str,
        input_fingerprint: str,
        payload: Mapping[str, Any],
    ) -> tuple[dict[str, Any], str, bool]:
        existing = self._conn.execute(
            """
            SELECT * FROM calculation
            WHERE kind = ? AND subject_key = ? AND input_fingerprint = ?
            """,
            (kind, subject_key, input_fingerprint),
        ).fetchone()
        if existing is not None:
            cached = json.loads(existing["result_json"])
            cached["calculation_id"] = existing["calculation_id"]
            cached["reused"] = True
            cached["actual_computation"] = 0
            return cached, existing["calculation_id"], True

        calculation_id = f"CALC-{uuid.uuid4().hex}"
        self._conn.execute(
            """
            INSERT INTO calculation (
                calculation_id, kind, subject_key, input_fingerprint,
                result_json, actual_computation, reused_calculation_id, created_at
            ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?)
            """,
            (
                calculation_id,
                kind,
                subject_key,
                input_fingerprint,
                json_dumps(dict(payload)),
                self.now(),
            ),
        )
        result = dict(payload)
        result["calculation_id"] = calculation_id
        result["reused"] = False
        result["actual_computation"] = 1
        return result, calculation_id, False

    def _compile_dictionary(
        self, locale: str, required_keys: Sequence[str]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any], str, bool]:
        dictionary = self.current_dictionary(locale)
        fingerprint_value = fingerprint(
            {
                "locale": locale,
                "entries": [
                    (
                        key,
                        entry["version"],
                        entry["label"],
                        entry["format"],
                        entry["status"],
                    )
                    for key, entry in sorted(dictionary.items())
                ],
            }
        )
        payload = {
            "locale": locale,
            "release_version": max((entry["version"] for entry in dictionary.values()), default=0),
            "labels": {key: dictionary[key]["label"] for key in sorted(dictionary)},
            "required_keys": list(required_keys),
        }
        calculation, calculation_id, reused = self._calculation(
            kind="dictionary_compile",
            subject_key=f"dictionary:{locale}",
            input_fingerprint=fingerprint_value,
            payload=payload,
        )
        return dictionary, calculation, calculation_id, reused

    def _assess_quality(
        self,
        quality: Mapping[str, Any],
        scope_code: str,
        effective_at: str,
    ) -> tuple[dict[str, Any], str, bool]:
        covered_scopes = quality["covered_scopes"]
        fingerprint_value = fingerprint(
            {
                "quality_id": quality["quality_id"],
                "version": quality["version"],
                "status": quality["status"],
                "conclusion": quality["conclusion"],
                "covered_scopes": covered_scopes,
                "valid_from": quality["valid_from"],
                "valid_to": quality["valid_to"],
                "scope_code": scope_code,
                "effective_at": effective_at,
            }
        )
        applicable = (
            quality["status"] == "effective"
            and scope_code in covered_scopes
            and time_covers(quality["valid_from"], quality["valid_to"], effective_at)
        )
        payload = {
            "quality_id": quality["quality_id"],
            "group_code": quality["group_code"],
            "device_code": quality["device_code"],
            "scope_code": scope_code,
            "conclusion": quality["conclusion"],
            "applicable": applicable,
            "covers_scope": scope_code in covered_scopes,
            "time_valid": time_covers(quality["valid_from"], quality["valid_to"], effective_at),
        }
        calculation, calculation_id, reused = self._calculation(
            kind="quality_assessment",
            subject_key=(f"quality:{quality['group_code']}:{quality['quality_id']}:{scope_code}"),
            input_fingerprint=fingerprint_value,
            payload=payload,
        )
        return calculation, calculation_id, reused

    def _report_from_row(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        report = dict(row)
        report["summary"] = json.loads(report.pop("summary_json"))
        entries: list[dict[str, Any]] = []
        entry_rows = connection.execute(
            """
            SELECT * FROM report_entry
            WHERE report_version_id = ?
            ORDER BY row_seq, entry_id
            """,
            (row["report_version_id"],),
        ).fetchall()
        for entry_row in entry_rows:
            entry = dict(entry_row)
            entry["payload"] = json.loads(entry.pop("payload_json"))
            entry["basis"] = json.loads(entry.pop("basis_json"))
            entries.append(entry)
        report["entries"] = entries
        return report

    def get_report(self, report_key: str, version: int | None = None) -> dict[str, Any] | None:
        if version is None:
            row = self._conn.execute(
                """
                SELECT * FROM report_version
                WHERE report_key = ? AND status = 'published'
                ORDER BY version DESC LIMIT 1
                """,
                (report_key,),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT * FROM report_version
                WHERE report_key = ? AND version = ? AND status = 'published'
                """,
                (report_key, version),
            ).fetchone()
        if row is None:
            return None
        return self._report_from_row(self._conn, row)

    def require_report(self, report_key: str, version: int | None = None) -> dict[str, Any]:
        report = self.get_report(report_key, version)
        if report is None:
            target = report_key if version is None else f"{report_key}#{version}"
            raise ReportNotFound(f"published daily report not found: {target}")
        return report

    def list_reports(self, report_key: str | None = None) -> list[dict[str, Any]]:
        if report_key is None:
            rows = self._conn.execute(
                """
                SELECT report_version_id, report_key, version, status, request_id,
                       report_date, shift, effective_at, duty_officer,
                       input_fingerprint, created_at, published_at,
                       previous_version_id, summary_json
                FROM report_version
                WHERE status = 'published'
                ORDER BY report_key, version
                """
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT report_version_id, report_key, version, status, request_id,
                       report_date, shift, effective_at, duty_officer,
                       input_fingerprint, created_at, published_at,
                       previous_version_id, summary_json
                FROM report_version
                WHERE report_key = ? AND status = 'published'
                ORDER BY version
                """,
                (report_key,),
            ).fetchall()
        reports = []
        for row in rows:
            report = dict(row)
            report["summary"] = json.loads(report.pop("summary_json"))
            reports.append(report)
        return reports

    def publish_report(
        self,
        *,
        report_key: str,
        report_date: str,
        device_codes: Sequence[str],
        request_id: str | None = None,
        shift: str = "day",
        effective_at: str | None = None,
        duty_officer: str | None = None,
        locale: str = "zh-CN",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        effective_at_value = effective_at or self.now()

        with self._transaction() as connection:
            plan = self.build_plan(
                report_key=report_key,
                report_date=report_date,
                device_codes=device_codes,
                shift=shift,
                effective_at=effective_at_value,
                locale=locale,
            )
            if not plan["ok"]:
                raise ReportDependencyNotReady(plan)

            edition_fingerprint = fingerprint(
                {
                    "report_key": report_key,
                    "report_date": report_date,
                    "shift": shift,
                    "effective_at": effective_at_value,
                    "locale": locale,
                    "device_codes": list(dict.fromkeys(device_codes)),
                    "plan": plan,
                }
            )
            request_id_value = request_id or f"REQ-{report_key}-{edition_fingerprint[:16]}"
            idempotency_key_value = idempotency_key or request_id_value

            existing_request = connection.execute(
                "SELECT * FROM publish_request WHERE request_id = ?",
                (request_id_value,),
            ).fetchone()
            if existing_request is not None and existing_request["status"] == "published":
                replayed = json.loads(existing_request["response_json"])
                replayed["ok"] = True
                replayed["already_applied"] = True
                replayed["replayed"] = True
                return replayed

            latest = connection.execute(
                """
                SELECT * FROM report_version
                WHERE report_key = ? AND status = 'published'
                ORDER BY version DESC LIMIT 1
                """,
                (report_key,),
            ).fetchone()
            if latest is not None and latest["input_fingerprint"] == edition_fingerprint:
                duplicate = self._report_from_row(connection, latest)
                duplicate["ok"] = True
                duplicate["already_applied"] = True
                duplicate["duplicate_edition"] = True
                duplicate["request_id"] = request_id_value
                return duplicate

            version = latest["version"] + 1 if latest is not None else 1
            previous_version_id = latest["report_version_id"] if latest is not None else None
            published_at = self.now()

            dictionary, dictionary_calculation, dictionary_calculation_id, dictionary_reused = (
                self._compile_dictionary(locale, plan["dictionary"]["required_keys"])
            )

            entry_specs: list[dict[str, Any]] = []
            quality_calculation_summary: list[dict[str, Any]] = []

            for dict_key in plan["dictionary"]["required_keys"]:
                dictionary_entry = dictionary[dict_key]
                entry_specs.append(
                    {
                        "section": "display_dictionary",
                        "device_code": (
                            dict_key.split(":", 1)[1] if dict_key.startswith("device:") else None
                        ),
                        "entry_key": f"dictionary:{dict_key}",
                        "payload": {
                            "dict_key": dict_key,
                            "locale": locale,
                            "version": dictionary_entry["version"],
                            "label": dictionary_entry["label"],
                            "format": dictionary_entry["format"],
                        },
                        "basis": {
                            "adoption": "common_display_dictionary_current_version",
                            "calculation_id": dictionary_calculation_id,
                            "reused_calculation": dictionary_reused,
                            "sources": [
                                {
                                    "source_kind": "display_dictionary",
                                    "source_id": f"{locale}:{dict_key}",
                                    "source_version": dictionary_entry["version"],
                                    "calculation_id": dictionary_calculation_id,
                                    "reused": dictionary_reused,
                                }
                            ],
                        },
                    }
                )

            device_summary: list[dict[str, Any]] = []
            for device_plan in plan["devices"]:
                group_code = device_plan["group_code"]
                meter_row = connection.execute(
                    "SELECT * FROM meter_count WHERE count_id = ?",
                    (device_plan["meter_count_id"],),
                ).fetchone()
                quality_row = connection.execute(
                    "SELECT * FROM quality_conclusion WHERE quality_id = ?",
                    (device_plan["quality_id"],),
                ).fetchone()
                assert meter_row is not None and quality_row is not None
                meter = dict(meter_row)
                quality = dict(quality_row)
                quality["covered_scopes"] = json.loads(quality["covered_scopes_json"])

                quality_calculation, quality_calculation_id, quality_reused = self._assess_quality(
                    quality, device_plan["scope_code"], effective_at_value
                )
                quality_calculation_summary.append(
                    {
                        "group_code": group_code,
                        "quality_id": quality["quality_id"],
                        "calculation_id": quality_calculation_id,
                        "reused": quality_reused,
                        "actual_computation": (
                            0 if quality_reused else quality_calculation["actual_computation"]
                        ),
                    }
                )

                meter_usage_value = canonical_amount(meter["usage_text"])
                usage_unit = meter["usage_unit"]
                meter_payload = {
                    "count_id": meter["count_id"],
                    "report_key": meter["report_key"],
                    "report_date": meter["report_date"],
                    "shift": meter["shift"],
                    "group_code": meter["group_code"],
                    "attribution": {
                        "device_code": meter["device_code"],
                        "device_name": meter["device_name"],
                        "account_no": meter["account_no"],
                        "attribution_revision": meter["attribution_revision"],
                        "correction_of_count_id": meter["correction_of_count_id"],
                        "source_document_no": meter["source_document_no"],
                        "issued_at": meter["issued_at"],
                    },
                    "scope_code": meter["scope_code"],
                    "reading": (
                        None
                        if meter["reading_text"] is None
                        else {"value": canonical_amount(meter["reading_text"])}
                    ),
                    "usage": {"value": meter_usage_value, "unit": meter["usage_unit"]},
                    "source_document_no": meter["source_document_no"],
                    "issued_at": meter["issued_at"],
                }

                quality_label = dictionary[f"quality:{quality['conclusion']}"]["label"]
                device_label = dictionary[f"device:{group_code}"]["label"]
                unit_label = dictionary[f"unit:{usage_unit}"]["label"]
                quality_payload = {
                    "quality_id": quality["quality_id"],
                    "group_code": quality["group_code"],
                    "device_code": quality["device_code"],
                    "scope_code": quality["scope_code"],
                    "covered_scopes": quality["covered_scopes"],
                    "conclusion": quality["conclusion"],
                    "label": quality_label,
                    "status": quality["status"],
                    "version": quality["version"],
                    "source_document_no": quality["source_document_no"],
                    "inspected_at": quality["inspected_at"],
                    "valid_from": quality["valid_from"],
                    "valid_to": quality["valid_to"],
                    "assessment": quality_calculation,
                }
                display_payload = {
                    "device_label": device_label,
                    "quality_label": quality_label,
                    "usage_display": f"{meter_usage_value} {unit_label}",
                    "dictionary_release_version": dictionary_calculation["release_version"],
                }
                device_payload = {
                    "group_code": group_code,
                    "device_code": group_code,
                    "meter": meter_payload,
                    "quality": quality_payload,
                    "display": display_payload,
                }

                meter_basis = {
                    "adoption": "latest issued count with exact group and corrected attribution",
                    "sources": [
                        {
                            "source_kind": "meter_count",
                            "source_id": meter["count_id"],
                            "source_version": meter["attribution_revision"],
                        }
                    ],
                }
                quality_basis = {
                    "adoption": "effective quality covering the selected count scope",
                    "calculation_id": quality_calculation_id,
                    "reused_calculation": quality_reused,
                    "sources": [
                        {
                            "source_kind": "quality_conclusion",
                            "source_id": quality["quality_id"],
                            "source_version": quality["version"],
                            "calculation_id": quality_calculation_id,
                            "reused": quality_reused,
                        }
                    ],
                }
                device_basis = {
                    "adoption": "whole device section resolved from versioned sources",
                    "calculation_ids": {
                        "quality_assessment": quality_calculation_id,
                        "dictionary_compile": dictionary_calculation_id,
                    },
                    "sources": [
                        {
                            "source_kind": "meter_count",
                            "source_id": meter["count_id"],
                            "source_version": meter["attribution_revision"],
                        },
                        {
                            "source_kind": "quality_conclusion",
                            "source_id": quality["quality_id"],
                            "source_version": quality["version"],
                            "calculation_id": quality_calculation_id,
                            "reused": quality_reused,
                        },
                        {
                            "source_kind": "display_dictionary",
                            "source_id": f"{locale}:device:{group_code}",
                            "source_version": dictionary[f"device:{group_code}"]["version"],
                            "calculation_id": dictionary_calculation_id,
                            "reused": dictionary_reused,
                        },
                        {
                            "source_kind": "display_dictionary",
                            "source_id": f"{locale}:quality:{quality['conclusion']}",
                            "source_version": dictionary[f"quality:{quality['conclusion']}"][
                                "version"
                            ],
                            "calculation_id": dictionary_calculation_id,
                            "reused": dictionary_reused,
                        },
                        {
                            "source_kind": "display_dictionary",
                            "source_id": f"{locale}:unit:{usage_unit}",
                            "source_version": dictionary[f"unit:{usage_unit}"]["version"],
                            "calculation_id": dictionary_calculation_id,
                            "reused": dictionary_reused,
                        },
                    ],
                }

                entry_specs.extend(
                    [
                        {
                            "section": "meter_count",
                            "device_code": group_code,
                            "entry_key": f"meter:{group_code}",
                            "payload": meter_payload,
                            "basis": meter_basis,
                        },
                        {
                            "section": "quality_conclusion",
                            "device_code": group_code,
                            "entry_key": f"quality:{group_code}",
                            "payload": quality_payload,
                            "basis": quality_basis,
                        },
                        {
                            "section": "daily_report_device",
                            "device_code": group_code,
                            "entry_key": f"device_report:{group_code}",
                            "payload": device_payload,
                            "basis": device_basis,
                        },
                    ]
                )
                device_summary.append(
                    {
                        "group_code": group_code,
                        "meter_count_id": meter["count_id"],
                        "attribution_device_code": meter["device_code"],
                        "usage": meter_usage_value,
                        "scope_code": meter["scope_code"],
                        "quality_id": quality["quality_id"],
                        "quality_version": quality["version"],
                        "quality_scope_covered": True,
                        "dictionary_release_version": dictionary_calculation["release_version"],
                        "quality_calculation_reused": quality_reused,
                        "dictionary_calculation_reused": dictionary_reused,
                    }
                )

            summary = {
                "report_key": report_key,
                "version": version,
                "report_date": report_date,
                "shift": shift,
                "effective_at": effective_at_value,
                "published_at": published_at,
                "duty_officer": duty_officer,
                "devices": device_summary,
                "counts": {
                    "device_groups": len(device_summary),
                    "entries": len(entry_specs),
                    "meter_counts": len(device_summary),
                    "quality_conclusions": len(device_summary),
                    "dictionary_keys": len(plan["dictionary"]["required_keys"]),
                },
                "calculations": {
                    "quality_assessment": {
                        "actual": sum(
                            item["actual_computation"] for item in quality_calculation_summary
                        ),
                        "reused": sum(1 for item in quality_calculation_summary if item["reused"]),
                        "items": quality_calculation_summary,
                    },
                    "dictionary_compile": {
                        "actual": 0 if dictionary_reused else 1,
                        "reused": dictionary_reused,
                        "calculation_id": dictionary_calculation_id,
                    },
                },
                "publish": {
                    "atomic_whole_edition": True,
                    "published_once": True,
                    "request_id": request_id_value,
                },
            }

            cursor = connection.execute(
                """
                INSERT INTO report_version (
                    report_key, version, status, request_id, idempotency_key,
                    report_date, shift, effective_at, duty_officer,
                    input_fingerprint, summary_json, created_at, published_at,
                    previous_version_id
                ) VALUES (?, ?, 'published', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_key,
                    version,
                    request_id_value,
                    idempotency_key_value,
                    report_date,
                    shift,
                    effective_at_value,
                    duty_officer,
                    edition_fingerprint,
                    json_dumps(summary),
                    published_at,
                    published_at,
                    previous_version_id,
                ),
            )
            report_version_id = cursor.lastrowid

            for row_seq, spec in enumerate(entry_specs, start=1):
                connection.execute(
                    """
                    INSERT INTO report_entry (
                        report_version_id, section, device_code, entry_key,
                        row_seq, payload_json, basis_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report_version_id,
                        spec["section"],
                        spec["device_code"],
                        spec["entry_key"],
                        row_seq,
                        json_dumps(spec["payload"]),
                        json_dumps(spec["basis"]),
                    ),
                )
                for source in spec["basis"].get("sources", []):
                    connection.execute(
                        """
                        INSERT INTO report_adoption (
                            report_version_id, entry_key, source_kind, source_id,
                            source_version, calculation_id
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            report_version_id,
                            spec["entry_key"],
                            source["source_kind"],
                            source["source_id"],
                            source.get("source_version"),
                            source.get("calculation_id"),
                        ),
                    )

            stored_row = connection.execute(
                "SELECT * FROM report_version WHERE report_version_id = ?",
                (report_version_id,),
            ).fetchone()
            result = self._report_from_row(connection, stored_row)
            result["ok"] = True
            result["already_applied"] = False
            result["request_id"] = request_id_value
            result["report_version_id"] = report_version_id

            connection.execute(
                """
                INSERT INTO publish_request (
                    request_id, report_key, idempotency_key, status,
                    report_version_id, response_json, created_at, completed_at
                ) VALUES (?, ?, ?, 'published', ?, ?, ?, ?)
                """,
                (
                    request_id_value,
                    report_key,
                    idempotency_key_value,
                    report_version_id,
                    json_dumps(result),
                    published_at,
                    published_at,
                ),
            )
            return result
