"""
Versioned binary/type handoffs for CSV imports.

A handoff is split into two independently versioned artifacts:

* CSV data, which carries the visible cell values.
* A JSON type manifest, which says - for each original source file, record
  and column - whether the cell is ordinary text, a base64-encoded BLOB,
  an explicit SQL ``NULL`` or a field that was not provided at all.

The same visible text can mean either text or binary data, so the manifest is
the authority for the storage class. A release is only applied when both
artifacts for the same source file and version are available, and the whole
release is written in one transaction. Each applied release is recorded so
older releases can still be read after newer ones have been applied.
"""

from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import io
import json
import pathlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .db import quote_identifier
from .utils import dedupe_keys, sqlite3

KIND_TEXT = "text"
KIND_BLOB = "blob"
KIND_NULL = "null"
KIND_MISSING = "missing"
VALID_KINDS = (KIND_TEXT, KIND_BLOB, KIND_NULL, KIND_MISSING)

HANDOFF_VERSION_COLUMN = "_handoff_version"
RELEASES_TABLE = "_sqlite_utils_handoff_releases"
CELLS_TABLE = "_sqlite_utils_handoff_cells"
STAGED_DATA_TABLE = "_sqlite_utils_handoff_staged_data"
DUPLICATES_TABLE = "_sqlite_utils_handoff_duplicates"

STATUS_APPLIED = "applied"
STATUS_ALREADY_APPLIED = "already-applied"
STATUS_AWAITING_MANIFEST = "awaiting-manifest"
STATUS_AWAITING_DATA = "awaiting-data"


class HandoffError(Exception):
    """Base class for handoff errors."""


class HandoffVersionMissing(HandoffError):
    """The data CSV did not declare a release version."""


class HandoffVersionMismatch(HandoffError):
    """The data CSV and type manifest declare different versions."""


class HandoffConflict(HandoffError):
    """The same source file and version was supplied with different content."""


class HandoffInvalid(HandoffError):
    """The data or manifest is structurally invalid."""


class HandoffCellMismatch(HandoffError):
    """A cell did not read back with the declared storage class and value."""


@dataclass(frozen=True)
class ColumnSpec:
    kind: str
    occurrence: int = 1

    def __post_init__(self) -> None:
        if self.kind not in VALID_KINDS:
            raise HandoffInvalid(
                "Unknown column kind {!r} - expected one of {}".format(
                    self.kind, ", ".join(VALID_KINDS)
                )
            )
        if self.occurrence < 1:
            raise HandoffInvalid("occurrence must be 1 or greater")


@dataclass
class TypeManifest:
    """A type manifest bound to one source file and release version."""

    version: str
    source_file: str
    records: dict[str, dict[str, ColumnSpec]] = field(default_factory=dict)
    record_key: str = "id"

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "source_file": self.source_file,
            "record_key": self.record_key,
            "records": {
                record: {
                    column: {
                        "kind": spec.kind,
                        **(
                            {"occurrence": spec.occurrence}
                            if spec.occurrence != 1
                            else {}
                        ),
                    }
                    for column, spec in columns.items()
                }
                for record, columns in self.records.items()
            },
        }

    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(
                self.as_dict(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf8")
        ).hexdigest()

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "TypeManifest":
        if not isinstance(value, dict):
            raise HandoffInvalid("Manifest must be a JSON object")
        version = value.get("version")
        source_file = value.get("source_file")
        if not isinstance(version, (str, int)) or not str(version):
            raise HandoffInvalid("Manifest must have a version")
        if not isinstance(source_file, str) or not source_file:
            raise HandoffInvalid("Manifest must have a source_file")
        record_key = value.get("record_key", "id")
        if not isinstance(record_key, str) or not record_key:
            raise HandoffInvalid("record_key must be a non-empty string")
        records = value.get("records")
        if not isinstance(records, dict):
            raise HandoffInvalid("Manifest records must be an object")

        parsed_records: dict[str, dict[str, ColumnSpec]] = {}
        for record, columns in records.items():
            if not isinstance(columns, dict):
                raise HandoffInvalid(
                    "Manifest record {!r} must map columns to kinds".format(record)
                )
            parsed_columns: dict[str, ColumnSpec] = {}
            for column, spec in columns.items():
                if not isinstance(column, str) or not column:
                    raise HandoffInvalid("Manifest column names must be strings")
                if column == HANDOFF_VERSION_COLUMN:
                    raise HandoffInvalid(
                        "{} is reserved for the data release version".format(
                            HANDOFF_VERSION_COLUMN
                        )
                    )
                if isinstance(spec, str):
                    parsed_columns[column] = ColumnSpec(spec)
                elif isinstance(spec, dict):
                    kind = spec.get("kind")
                    if not isinstance(kind, str):
                        raise HandoffInvalid(
                            "Manifest column {!r} must have a kind".format(column)
                        )
                    occurrence = spec.get("occurrence", 1)
                    if not isinstance(occurrence, int) or isinstance(occurrence, bool):
                        raise HandoffInvalid(
                            "Manifest occurrence for {!r} must be an integer".format(
                                column
                            )
                        )
                    unknown = set(spec) - {"kind", "occurrence"}
                    if unknown:
                        raise HandoffInvalid(
                            "Unknown manifest keys for {!r}: {}".format(
                                column, ", ".join(sorted(unknown))
                            )
                        )
                    parsed_columns[column] = ColumnSpec(kind, occurrence)
                else:
                    raise HandoffInvalid(
                        "Manifest column {!r} must be a kind string or object".format(
                            column
                        )
                    )
            parsed_records[str(record)] = parsed_columns
        return cls(
            version=str(version),
            source_file=source_file,
            records=parsed_records,
            record_key=record_key,
        )

    @classmethod
    def from_json(cls, value: Any) -> "TypeManifest":
        if isinstance(value, TypeManifest):
            return value
        if isinstance(value, dict):
            return cls.from_dict(value)
        if isinstance(value, bytes):
            value = value.decode("utf-8-sig")
        if isinstance(value, pathlib.Path):
            value = value.read_text(encoding="utf-8-sig")
        if hasattr(value, "read"):
            value = value.read()
            if isinstance(value, bytes):
                value = value.decode("utf-8-sig")
        if isinstance(value, str):
            stripped = value.lstrip()
            if not (stripped.startswith("{") or stripped.startswith("[")):
                path = pathlib.Path(value)
                if not path.exists():
                    raise HandoffInvalid("Manifest file not found: {}".format(value))
                value = path.read_text(encoding="utf-8-sig")
            try:
                decoded = json.loads(value)
            except ValueError as ex:
                raise HandoffInvalid("Invalid manifest JSON: {}".format(ex)) from ex
            if not isinstance(decoded, dict):
                raise HandoffInvalid("Manifest must be a JSON object")
            return cls.from_dict(decoded)
        raise HandoffInvalid("Manifest must be a JSON object or file")


@dataclass
class HandoffOutcome:
    status: str
    source_file: str
    version: str | None
    table: str
    records_written: int = 0
    cells_written: int = 0
    data_sha256: str | None = None
    manifest_sha256: str | None = None
    duplicate_cells: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "source_file": self.source_file,
            "version": self.version,
            "table": self.table,
            "records_written": self.records_written,
            "cells_written": self.cells_written,
            "data_sha256": self.data_sha256,
            "manifest_sha256": self.manifest_sha256,
            "duplicate_cells": self.duplicate_cells,
        }


@dataclass
class _ParsedData:
    headers: list[str]
    fieldnames: list[str]
    rows: list[dict[str, str]]
    version: str | None
    digest: str

    def as_stored_dict(self) -> dict[str, Any]:
        return {
            "headers": self.headers,
            "fieldnames": self.fieldnames,
            "rows": self.rows,
            "version": self.version,
        }

    @classmethod
    def from_stored_dict(cls, value: dict[str, Any], digest: str) -> "_ParsedData":
        return cls(
            headers=value["headers"],
            fieldnames=value["fieldnames"],
            rows=value["rows"],
            version=value.get("version"),
            digest=digest,
        )


def _read_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, pathlib.Path):
        return value.read_bytes()
    if hasattr(value, "read"):
        data = value.read()
        if isinstance(data, bytes):
            return data
        if isinstance(data, str):
            return data.encode("utf-8")
        raise HandoffInvalid("Data file object did not return bytes or text")
    if isinstance(value, str):
        if "\n" not in value:
            path = pathlib.Path(value)
            if path.exists():
                return path.read_bytes()
        return value.encode("utf-8")
    raise HandoffInvalid("Data must be bytes, text, a file object or a path")


def _canonical_data_digest(parsed: _ParsedData) -> str:
    # Column order and row order do not matter, but duplicate occurrences do:
    # they have distinct keys such as note and note_2.
    records = [
        {key: row[key] for key in sorted(row)}
        for row in sorted(
            parsed.rows,
            key=lambda row: json.dumps(
                {key: row[key] for key in sorted(row)},
                sort_keys=True,
                ensure_ascii=False,
            ),
        )
    ]
    payload = {
        "version": parsed.version,
        "records": records,
    }
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf8")
    ).hexdigest()


def _parse_csv_data(data: Any, version: str | None) -> _ParsedData:
    raw = _read_bytes(data)
    decoded = io.TextIOWrapper(
        io.BytesIO(raw), encoding="utf-8-sig", newline=""
    )
    try:
        reader = csv.reader(decoded)
        try:
            headers = next(reader)
        except StopIteration:
            raise HandoffInvalid("Handoff CSV data is empty")
        if not headers:
            raise HandoffInvalid("Handoff CSV data has no header row")
        fieldnames = dedupe_keys(headers)
        rows: list[dict[str, str]] = []
        for line_number, row in enumerate(reader, start=2):
            if len(row) != len(headers):
                raise HandoffInvalid(
                    "Handoff CSV row {} has {} cells but the header has {}".format(
                        line_number, len(row), len(headers)
                    )
                )
            rows.append(dict(zip(fieldnames, row)))
    finally:
        decoded.close()

    version_columns = [
        fieldnames[i]
        for i, header in enumerate(headers)
        if header == HANDOFF_VERSION_COLUMN
    ]
    if len(version_columns) > 1:
        raise HandoffInvalid(
            "{} must appear only once in the CSV header".format(
                HANDOFF_VERSION_COLUMN
            )
        )
    data_version = None
    if version_columns:
        key = version_columns[0]
        values = {row[key] for row in rows}
        if len(values) != 1:
            raise HandoffInvalid(
                "Every row must carry the same {} value".format(
                    HANDOFF_VERSION_COLUMN
                )
            )
        data_version = values.pop()
        if not data_version:
            raise HandoffVersionMissing(
                "{} values must not be empty".format(HANDOFF_VERSION_COLUMN)
            )
    if version is not None and data_version is not None:
        if str(version) != data_version:
            raise HandoffVersionMismatch(
                "Data declares version {!r} but the caller supplied {!r}".format(
                    data_version, str(version)
                )
            )
    if data_version is None and version is None:
        raise HandoffVersionMissing(
            "The CSV data must declare its release in a {} column, or pass "
            "version= explicitly".format(HANDOFF_VERSION_COLUMN)
        )
    resolved_version = data_version if data_version is not None else str(version)

    parsed = _ParsedData(
        headers=headers,
        fieldnames=fieldnames,
        rows=rows,
        version=resolved_version,
        digest="",
    )
    parsed.digest = _canonical_data_digest(parsed)
    return parsed


def _existing_release(
    db: Any, source_file: str, version: str, table: str
) -> dict[str, Any] | None:
    if RELEASES_TABLE not in db.table_names():
        return None
    row = db.execute(
        "select data_sha256, manifest_sha256, applied_at, record_count, cell_count "
        "from {} where source_file = ? and version = ? and table_name = ?".format(
            quote_identifier(RELEASES_TABLE)
        ),
        [source_file, version, table],
    ).fetchone()
    if row is None:
        return None
    return {
        "data_sha256": row[0],
        "manifest_sha256": row[1],
        "applied_at": row[2],
        "record_count": row[3],
        "cell_count": row[4],
    }


def _ensure_tables(db: Any) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS {} ("
        "source_file TEXT NOT NULL, version TEXT NOT NULL, "
        "table_name TEXT NOT NULL, data_sha256 TEXT, manifest_sha256 TEXT, "
        "record_count INTEGER NOT NULL, cell_count INTEGER NOT NULL, "
        "applied_at TEXT NOT NULL, "
        "PRIMARY KEY (source_file, version, table_name))".format(
            quote_identifier(RELEASES_TABLE)
        )
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS {} ("
        "source_file TEXT NOT NULL, version TEXT NOT NULL, "
        "table_name TEXT NOT NULL, record TEXT NOT NULL, "
        "column_name TEXT NOT NULL, kind TEXT NOT NULL, "
        "text_value TEXT, blob_value BLOB, occurrence INTEGER NOT NULL, "
        "PRIMARY KEY (source_file, version, table_name, record, column_name))".format(
            quote_identifier(CELLS_TABLE)
        )
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS {} ("
        "source_file TEXT NOT NULL, version TEXT NOT NULL, "
        "table_name TEXT NOT NULL, data_json TEXT, data_sha256 TEXT, "
        "manifest_json TEXT, manifest_sha256 TEXT, staged_at TEXT NOT NULL, "
        "PRIMARY KEY (source_file, version, table_name))".format(
            quote_identifier(STAGED_DATA_TABLE)
        )
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS {} ("
        "source_file TEXT NOT NULL, version TEXT NOT NULL, "
        "table_name TEXT NOT NULL, record TEXT NOT NULL, "
        "column_name TEXT NOT NULL, occurrence INTEGER NOT NULL, "
        "csv_key TEXT NOT NULL, csv_value TEXT, applied_key TEXT, "
        "applied_kind TEXT, "
        "PRIMARY KEY (source_file, version, table_name, record, csv_key))".format(
            quote_identifier(DUPLICATES_TABLE)
        )
    )


def _stage(
    db: Any,
    *,
    source_file: str,
    version: str,
    table: str,
    data: _ParsedData | None,
    manifest: TypeManifest | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    _ensure_tables(db)
    if STAGED_DATA_TABLE not in db.table_names():
        raise AssertionError("staging table was not created")
    row = db.execute(
        "select data_sha256, manifest_sha256 from {} "
        "where source_file = ? and version = ? and table_name = ?".format(
            quote_identifier(STAGED_DATA_TABLE)
        ),
        [source_file, version, table],
    ).fetchone()
    existing_data_sha = row[0] if row else None
    existing_manifest_sha = row[1] if row else None
    if data is not None and existing_data_sha not in (None, data.digest):
        raise HandoffConflict(
            "Staged data for {} version {} has different content".format(
                source_file, version
            )
        )
    if manifest is not None and existing_manifest_sha not in (
        None,
        manifest.digest(),
    ):
        raise HandoffConflict(
            "Staged manifest for {} version {} has different content".format(
                source_file, version
            )
        )
    data_json = (
        json.dumps(data.as_stored_dict(), ensure_ascii=False)
        if data is not None
        else None
    )
    manifest_json = (
        json.dumps(manifest.as_dict(), sort_keys=True, ensure_ascii=False)
        if manifest is not None
        else None
    )
    db.execute(
        "insert into {} (source_file, version, table_name, data_json, "
        "data_sha256, manifest_json, manifest_sha256, staged_at) values "
        "(?, ?, ?, ?, ?, ?, ?, ?) "
        "on conflict(source_file, version, table_name) do update set "
        "data_json = coalesce(excluded.data_json, data_json), "
        "data_sha256 = coalesce(excluded.data_sha256, data_sha256), "
        "manifest_json = coalesce(excluded.manifest_json, manifest_json), "
        "manifest_sha256 = coalesce(excluded.manifest_sha256, manifest_sha256), "
        "staged_at = excluded.staged_at".format(quote_identifier(STAGED_DATA_TABLE)),
        [
            source_file,
            version,
            table,
            data_json,
            data.digest if data is not None else None,
            manifest_json,
            manifest.digest() if manifest is not None else None,
            _now(),
        ],
    )
    staged = db.execute(
        "select data_json, data_sha256, manifest_json, manifest_sha256 "
        "from {} where source_file = ? and version = ? and table_name = ?".format(
            quote_identifier(STAGED_DATA_TABLE)
        ),
        [source_file, version, table],
    ).fetchone()
    staged_data = (
        {"json": json.loads(staged[0]), "sha256": staged[1]}
        if staged[0] is not None
        else None
    )
    staged_manifest = (
        {"json": json.loads(staged[2]), "sha256": staged[3]}
        if staged[2] is not None
        else None
    )
    return staged_data, staged_manifest


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _resolve_key(
    headers: list[str], fieldnames: list[str], column: str, occurrence: int
) -> str:
    positions = [i for i, header in enumerate(headers) if header == column]
    if not positions:
        raise HandoffInvalid(
            "Column {!r} is not present in the CSV data".format(column)
        )
    if occurrence > len(positions):
        raise HandoffInvalid(
            "Column {!r} has {} occurrence(s), manifest asked for {}".format(
                column, len(positions), occurrence
            )
        )
    return fieldnames[positions[occurrence - 1]]


def _manifest_records_for_data(
    data: _ParsedData, manifest: TypeManifest
) -> tuple[str, dict[str, dict[str, ColumnSpec]]]:
    record_key = manifest.record_key
    record_keys = [
        fieldname for fieldname in data.fieldnames if fieldname == record_key
    ]
    if len(record_keys) != 1:
        raise HandoffInvalid(
            "Record key {!r} must appear exactly once in the CSV header".format(
                record_key
            )
        )
    data_records = [row[record_key] for row in data.rows]
    if len(set(data_records)) != len(data_records):
        raise HandoffInvalid(
            "Record key {!r} values must be unique in the CSV data".format(record_key)
        )
    manifest_records = set(manifest.records)
    data_record_set = set(data_records)
    if manifest_records != data_record_set:
        missing = sorted(data_record_set - manifest_records)
        extra = sorted(manifest_records - data_record_set)
        raise HandoffInvalid(
            "Manifest record coverage does not match the data: "
            "missing={} extra={}".format(missing, extra)
        )
    return record_key, {
        record: manifest.records[record] for record in data_records
    }


def _decode_blob(value: str, record: str, column: str) -> bytes:
    try:
        return base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError) as ex:
        raise HandoffInvalid(
            "Record {!r} column {!r} is declared a BLOB but is not valid base64: {}"
            .format(record, column, ex)
        ) from ex


def _build_documents(
    data: _ParsedData, manifest: TypeManifest
) -> tuple[
    str,
    list[dict[str, Any]],
    list[tuple[str, str, str, object]],
    list[dict[str, Any]],
    dict[str, str],
]:
    record_key, specs_by_record = _manifest_records_for_data(data, manifest)
    docs: list[dict[str, Any]] = []
    expected: list[tuple[str, str, str, object]] = []
    duplicates: list[dict[str, Any]] = []
    declared_types: dict[str, str] = {}

    # Work out which columns the manifest declares, and the column type used
    # if the target table has to be created or altered.
    for columns in specs_by_record.values():
        for column, spec in columns.items():
            if spec.kind == KIND_MISSING or column == record_key:
                continue
            if spec.kind == KIND_BLOB:
                declared_types[column] = "BLOB"
            else:
                declared_types.setdefault(column, "TEXT")

    if record_key not in declared_types:
        values = [row[record_key] for row in data.rows]
        declared_types[record_key] = (
            "INTEGER"
            if all(_looks_like_integer(value) for value in values)
            else "TEXT"
        )
    # Every column is declared as TEXT or BLOB for the table creation. BLOB
    # cells are Python bytes, text cells are strings, and SQL NULL is None -
    # SQLite stores each with the matching storage class regardless of the
    # declared affinity.

    for row in data.rows:
        record = row[record_key]
        columns = specs_by_record[record]
        doc: dict[str, Any] = {record_key: row[record_key]}
        used_keys: dict[str, str] = {}
        for column, spec in columns.items():
            if spec.kind == KIND_MISSING:
                continue
            key = _resolve_key(data.headers, data.fieldnames, column, spec.occurrence)
            used_keys[column] = key
            if spec.kind == KIND_NULL:
                doc[column] = None
                expected.append((record, column, KIND_NULL, None))
            elif spec.kind == KIND_TEXT:
                doc[column] = row[key]
                expected.append((record, column, KIND_TEXT, row[key]))
            elif spec.kind == KIND_BLOB:
                value = _decode_blob(row[key], record, column)
                doc[column] = value
                expected.append((record, column, KIND_BLOB, value))
        docs.append(doc)

        # Any repeated header beyond the occurrence the manifest bound is a
        # reflow artefact. Record it for audit but never write it.
        for original in dict.fromkeys(data.headers):
            positions = [
                i for i, header in enumerate(data.headers) if header == original
            ]
            if len(positions) < 2:
                continue
            bound_key = used_keys.get(original)
            for occurrence, position in enumerate(positions, start=1):
                key = data.fieldnames[position]
                if bound_key is not None and key == bound_key:
                    continue
                duplicates.append(
                    {
                        "record": record,
                        "column_name": original,
                        "occurrence": occurrence,
                        "csv_key": key,
                        "csv_value": row[key],
                        "applied_key": bound_key,
                        "applied_kind": (
                            columns[original].kind if original in columns else None
                        ),
                    }
                )
    return record_key, docs, expected, duplicates, declared_types


def _looks_like_integer(value: str) -> bool:
    try:
        int(value)
        return True
    except (TypeError, ValueError):
        return False


def _create_table_if_needed(
    db: Any, table: str, declared_types: dict[str, str], record_key: str
) -> None:
    if table in db.table_names():
        return
    db[table].create(declared_types, pk=record_key)


def _verify_cells(
    db: Any,
    table: str,
    record_key: str,
    docs: list[dict[str, Any]],
    expected: list[tuple[str, str, str, object]],
    missing_snapshot: list[tuple[str, str, object, object]],
) -> None:
    record_values = {str(doc[record_key]): doc[record_key] for doc in docs}
    for record, column, kind, expected_value in expected:
        pk_value = record_values[record]
        row = db.execute(
            "select typeof({column}), {column} from {table} where {pk} = ?".format(
                column=quote_identifier(column),
                table=quote_identifier(table),
                pk=quote_identifier(record_key),
            ),
            [pk_value],
        ).fetchone()
        if row is None:
            raise HandoffCellMismatch(
                "Record {!r} disappeared while applying the handoff".format(record)
            )
        actual_type, actual_value = row
        if kind == KIND_TEXT:
            ok = actual_type == "text" and actual_value == expected_value
        elif kind == KIND_BLOB:
            ok = actual_type == "blob" and actual_value == expected_value
        else:
            ok = actual_type == "null" and actual_value is None
        if not ok:
            raise HandoffCellMismatch(
                "Record {!r} column {!r}: expected {} with value {!r}, "
                "read back typeof={!r} value={!r}".format(
                    record,
                    column,
                    kind,
                    expected_value,
                    actual_type,
                    actual_value,
                )
            )
    # A field the manifest declares missing must not disturb any value that
    # was already there.
    for record, column, previous_type, previous_value in missing_snapshot:
        pk_value = record_values[record]
        actual_type, actual_value = db.execute(
            "select typeof({column}), {column} from {table} where {pk} = ?".format(
                column=quote_identifier(column),
                table=quote_identifier(table),
                pk=quote_identifier(record_key),
            ),
            [pk_value],
        ).fetchone()
        if (actual_type, actual_value) != (previous_type, previous_value):
            raise HandoffCellMismatch(
                "Record {!r} column {!r} was declared missing but changed from "
                "typeof={!r} value={!r} to typeof={!r} value={!r}".format(
                    record,
                    column,
                    previous_type,
                    previous_value,
                    actual_type,
                    actual_value,
                )
            )


def _snapshot_missing_cells(
    db: Any,
    table: str,
    record_key: str,
    manifest: TypeManifest,
    docs: list[dict[str, Any]],
) -> list[tuple[str, str, object, object]]:
    """Capture existing values for fields declared missing before any write."""
    if table not in db.table_names():
        return []
    existing_columns = {column.name for column in db[table].columns}
    record_values = {str(doc[record_key]): doc[record_key] for doc in docs}
    snapshot = []
    for record, columns in manifest.records.items():
        missing_columns = [
            column
            for column, spec in columns.items()
            if spec.kind == KIND_MISSING and column in existing_columns
        ]
        if not missing_columns:
            continue
        select = ", ".join(
            "typeof({0}), {0}".format(quote_identifier(column))
            for column in missing_columns
        )
        row = db.execute(
            "select {select} from {table} where {pk} = ?".format(
                select=select,
                table=quote_identifier(table),
                pk=quote_identifier(record_key),
            ),
            [record_values[record]],
        ).fetchone()
        if row is None:
            continue
        for index, column in enumerate(missing_columns):
            snapshot.append((record, column, row[index * 2], row[index * 2 + 1]))
    return snapshot


def _store_release(
    db: Any,
    *,
    source_file: str,
    version: str,
    table: str,
    data_digest: str,
    manifest_digest: str,
    manifest: TypeManifest,
    docs: list[dict[str, Any]],
    duplicates: list[dict[str, Any]],
) -> int:
    record_key = manifest.record_key
    cell_count = 0
    docs_by_record = {str(doc[record_key]): doc for doc in docs}
    for record, columns in manifest.records.items():
        doc = docs_by_record[record]
        for column, spec in columns.items():
            value = doc.get(column, None)
            text_value: str | None = None
            blob_value: bytes | None = None
            if spec.kind == KIND_TEXT and isinstance(value, str):
                text_value = value
            elif spec.kind == KIND_BLOB and isinstance(value, bytes):
                blob_value = value
            db.execute(
                "insert or replace into {} (source_file, version, table_name, "
                "record, column_name, kind, text_value, blob_value, occurrence) "
                "values (?, ?, ?, ?, ?, ?, ?, ?, ?)".format(
                    quote_identifier(CELLS_TABLE)
                ),
                [
                    source_file,
                    version,
                    table,
                    record,
                    column,
                    spec.kind,
                    text_value,
                    blob_value,
                    spec.occurrence,
                ],
            )
            cell_count += 1
    db.execute(
        "insert into {} (source_file, version, table_name, data_sha256, "
        "manifest_sha256, record_count, cell_count, applied_at) "
        "values (?, ?, ?, ?, ?, ?, ?, ?)".format(quote_identifier(RELEASES_TABLE)),
        [
            source_file,
            version,
            table,
            data_digest,
            manifest_digest,
            len(docs),
            cell_count,
            _now(),
        ],
    )
    for duplicate in duplicates:
        db.execute(
            "insert or replace into {} (source_file, version, table_name, "
            "record, column_name, occurrence, csv_key, csv_value, "
            "applied_key, applied_kind) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)".format(
                quote_identifier(DUPLICATES_TABLE)
            ),
            [
                source_file,
                version,
                table,
                duplicate["record"],
                duplicate["column_name"],
                duplicate["occurrence"],
                duplicate["csv_key"],
                duplicate["csv_value"],
                duplicate["applied_key"],
                duplicate["applied_kind"],
            ],
        )
    return cell_count


def _apply_release(
    db: Any,
    *,
    table: str,
    source_file: str,
    version: str,
    data: _ParsedData,
    manifest: TypeManifest,
) -> HandoffOutcome:
    if manifest.version != version:
        raise HandoffVersionMismatch(
            "Manifest declares version {!r} but the data is version {!r}".format(
                manifest.version, version
            )
        )
    if manifest.source_file != source_file:
        raise HandoffVersionMismatch(
            "Manifest is bound to source {!r}, not {!r}".format(
                manifest.source_file, source_file
            )
        )
    record_key, docs, expected, duplicates, declared_types = _build_documents(
        data, manifest
    )
    outcome = HandoffOutcome(
        status=STATUS_APPLIED,
        source_file=source_file,
        version=version,
        table=table,
        records_written=len(docs),
        data_sha256=data.digest,
        manifest_sha256=manifest.digest(),
        duplicate_cells=duplicates,
    )
    with db.atomic():
        _ensure_tables(db)
        _create_table_if_needed(db, table, declared_types, record_key)
        missing_snapshot = _snapshot_missing_cells(
            db, table, record_key, manifest, docs
        )
        if docs:
            db[table].upsert_all(docs, pk=record_key, alter=True)
        _verify_cells(
            db, table, record_key, docs, expected, missing_snapshot
        )
        outcome.cells_written = _store_release(
            db,
            source_file=source_file,
            version=version,
            table=table,
            data_digest=data.digest,
            manifest_digest=manifest.digest(),
            manifest=manifest,
            docs=docs,
            duplicates=duplicates,
        )
        db.execute(
            "delete from {} where source_file = ? and version = ? "
            "and table_name = ?".format(quote_identifier(STAGED_DATA_TABLE)),
            [source_file, version, table],
        )
    return outcome


def apply_handoff(
    db: Any,
    table: str,
    *,
    source_file: str,
    data: Any | None = None,
    manifest: Any | None = None,
    version: str | None = None,
) -> HandoffOutcome:
    """
    Apply one release of a versioned binary/type handoff.

    ``data`` is CSV bytes, text, a file object or a path. It must declare its
    release in a ``_handoff_version`` column, or the version= argument. The
    ``manifest`` is a :class:`TypeManifest`, JSON object, JSON text or path.

    Either artifact may arrive first. Until both artifacts for the same source
    file and version are available nothing is written to the target table. A
    later call with the missing artifact applies the release atomically.

    Applying the same source file and version again with the same content is a
    no-op. Supplying different content for an already applied version raises
    :class:`HandoffConflict` and changes nothing.
    """
    if data is None and manifest is None:
        raise HandoffInvalid("Provide data, manifest or both")

    parsed_data: _ParsedData | None = None
    parsed_manifest: TypeManifest | None = None
    if data is not None:
        parsed_data = _parse_csv_data(data, version)
    if manifest is not None:
        parsed_manifest = TypeManifest.from_json(manifest)

    resolved_version = version
    if parsed_data is not None:
        resolved_version = parsed_data.version
    if parsed_manifest is not None:
        if resolved_version is not None and parsed_manifest.version != resolved_version:
            raise HandoffVersionMismatch(
                "Manifest declares version {!r} but the data is version {!r}".format(
                    parsed_manifest.version, resolved_version
                )
            )
        resolved_version = parsed_manifest.version
        if parsed_manifest.source_file != source_file:
            raise HandoffVersionMismatch(
                "Manifest is bound to source {!r}, not {!r}".format(
                    parsed_manifest.source_file, source_file
                )
            )
    if resolved_version is None:
        raise HandoffVersionMissing("Could not determine the release version")

    release = _existing_release(db, source_file, resolved_version, table)
    if release is not None:
        if parsed_data is not None and release["data_sha256"] != parsed_data.digest:
            raise HandoffConflict(
                "{} version {} was already applied with different data".format(
                    source_file, resolved_version
                )
            )
        if (
            parsed_manifest is not None
            and release["manifest_sha256"] != parsed_manifest.digest()
        ):
            raise HandoffConflict(
                "{} version {} was already applied with a different manifest".format(
                    source_file, resolved_version
                )
            )
        return HandoffOutcome(
            status=STATUS_ALREADY_APPLIED,
            source_file=source_file,
            version=resolved_version,
            table=table,
            records_written=release["record_count"],
            cells_written=release["cell_count"],
            data_sha256=release["data_sha256"],
            manifest_sha256=release["manifest_sha256"],
        )

    staged_data: dict[str, Any] | None = None
    staged_manifest: dict[str, Any] | None = None
    if STAGED_DATA_TABLE in db.table_names():
        row = db.execute(
            "select data_json, data_sha256, manifest_json, manifest_sha256 "
            "from {} where source_file = ? and version = ? and table_name = ?".format(
                quote_identifier(STAGED_DATA_TABLE)
            ),
            [source_file, resolved_version, table],
        ).fetchone()
        if row is not None:
            staged_data = (
                {"json": json.loads(row[0]), "sha256": row[1]}
                if row[0] is not None
                else None
            )
            staged_manifest = (
                {"json": json.loads(row[2]), "sha256": row[3]}
                if row[2] is not None
                else None
            )
            if parsed_data is not None and staged_data and (
                staged_data["sha256"] != parsed_data.digest
            ):
                raise HandoffConflict(
                    "Staged data for {} version {} has different content".format(
                        source_file, resolved_version
                    )
                )
            if parsed_manifest is not None and staged_manifest and (
                staged_manifest["sha256"] != parsed_manifest.digest()
            ):
                raise HandoffConflict(
                    "Staged manifest for {} version {} has different content".format(
                        source_file, resolved_version
                    )
                )

    if parsed_data is None and staged_data is not None:
        parsed_data = _ParsedData.from_stored_dict(
            staged_data["json"], staged_data["sha256"]
        )
    if parsed_manifest is None and staged_manifest is not None:
        parsed_manifest = TypeManifest.from_dict(staged_manifest["json"])

    # An artifact arrives without its counterpart: keep what we have, write
    # nothing to the target table, and report what the release is waiting for.
    if parsed_data is not None and parsed_manifest is None:
        with db.atomic():
            _stage(
                db,
                source_file=source_file,
                version=resolved_version,
                table=table,
                data=parsed_data,
                manifest=None,
            )
        return HandoffOutcome(
            status=STATUS_AWAITING_MANIFEST,
            source_file=source_file,
            version=resolved_version,
            table=table,
            data_sha256=parsed_data.digest,
        )
    if parsed_manifest is not None and parsed_data is None:
        with db.atomic():
            _stage(
                db,
                source_file=source_file,
                version=resolved_version,
                table=table,
                data=None,
                manifest=parsed_manifest,
            )
        return HandoffOutcome(
            status=STATUS_AWAITING_DATA,
            source_file=source_file,
            version=resolved_version,
            table=table,
            manifest_sha256=parsed_manifest.digest(),
        )

    assert parsed_data is not None and parsed_manifest is not None
    return _apply_release(
        db,
        table=table,
        source_file=source_file,
        version=resolved_version,
        data=parsed_data,
        manifest=parsed_manifest,
    )


def read_handoff_version(
    db: Any, source_file: str, version: str, table: str | None = None
) -> dict[str, Any]:
    """
    Read the recorded snapshot of an already applied release.

    This reads the provenance tables, not the current target table, so an
    older release remains readable after newer releases have changed values.
    """
    if RELEASES_TABLE not in db.table_names():
        raise HandoffError("No handoff releases have been applied")
    rows = db.execute(
        "select table_name, data_sha256, manifest_sha256, record_count, "
        "cell_count, applied_at from {} where source_file = ? and version = ?".format(
            quote_identifier(RELEASES_TABLE)
        ),
        [source_file, version],
    ).fetchall()
    if not rows:
        raise HandoffError(
            "No applied release for {} version {}".format(source_file, version)
        )
    if table is None:
        if len(rows) != 1:
            raise HandoffError(
                "Multiple tables used this release - pass table= explicitly"
            )
        table = rows[0][0]
    matching = [row for row in rows if row[0] == table]
    if not matching:
        raise HandoffError(
            "No applied release for {} version {} in table {}".format(
                source_file, version, table
            )
        )
    release = matching[0]
    records: dict[str, dict[str, dict[str, Any]]] = {}
    for record, column, kind, text_value, blob_value, occurrence in db.execute(
        "select record, column_name, kind, text_value, blob_value, occurrence "
        "from {} where source_file = ? and version = ? and table_name = ? "
        "order by record, column_name".format(quote_identifier(CELLS_TABLE)),
        [source_file, version, table],
    ).fetchall():
        if kind == KIND_TEXT:
            value: Any = text_value
        elif kind == KIND_BLOB:
            value = blob_value
        else:
            value = None
        records.setdefault(record, {})[column] = {
            "kind": kind,
            "value": value,
            "occurrence": occurrence,
        }
    return {
        "source_file": source_file,
        "version": version,
        "table": table,
        "data_sha256": release[1],
        "manifest_sha256": release[2],
        "record_count": release[3],
        "cell_count": release[4],
        "applied_at": release[5],
        "records": records,
    }


def read_handoff_duplicates(
    db: Any, source_file: str, version: str
) -> list[dict[str, Any]]:
    """
    Read the duplicate-column audit for an applied release.

    Each row is a CSV column occurrence that was present in the data but was
    not bound by the manifest, so it was deliberately left unwritten.
    """
    if DUPLICATES_TABLE not in db.table_names():
        return []
    rows = db.execute(
        "select table_name, record, column_name, occurrence, csv_key, "
        "csv_value, applied_key, applied_kind from {} "
        "where source_file = ? and version = ? "
        "order by record, column_name, occurrence".format(
            quote_identifier(DUPLICATES_TABLE)
        ),
        [source_file, version],
    ).fetchall()
    return [
        {
            "table": row[0],
            "record": row[1],
            "column_name": row[2],
            "occurrence": row[3],
            "csv_key": row[4],
            "csv_value": row[5],
            "applied_key": row[6],
            "applied_kind": row[7],
        }
        for row in rows
    ]


# Keep sqlite3 imported so handoff errors made inside a transaction can be
# identified by callers that already import it from this package.
__all__ = [
    "ColumnSpec",
    "HandoffCellMismatch",
    "HandoffConflict",
    "HandoffError",
    "HandoffInvalid",
    "HandoffOutcome",
    "HandoffVersionMissing",
    "HandoffVersionMismatch",
    "TypeManifest",
    "apply_handoff",
    "read_handoff_duplicates",
    "read_handoff_version",
    "sqlite3",
]
