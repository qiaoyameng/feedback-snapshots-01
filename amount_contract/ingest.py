"""Persistence and verification helpers for the amount contract."""

from __future__ import annotations

import datetime
import decimal
import json
from typing import Any, Iterable, Mapping

import sqlalchemy as sa

from amount_contract.contract import (
    Disposition,
    Evaluation,
    RunReport,
    evaluate_source,
    parse_payload,
    prepare_correction,
    select_source_rows,
    source_mapping_from_staging,
    LEGACY_ROW_VERSION,
)

_COLUMN_CACHE: dict[tuple[str, str], set[str]] = {}


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def _table_columns(conn: sa.Connection, table_name: str) -> set[str]:
    key = (str(conn.engine.url), table_name)
    if key not in _COLUMN_CACHE:
        inspector = sa.inspect(conn)
        _COLUMN_CACHE[key] = {
            column["name"] for column in inspector.get_columns(table_name)
        }
    return _COLUMN_CACHE[key]


def insert_rows(
    conn: sa.Connection, table_name: str, rows: Iterable[Mapping[str, Any]]
) -> int:
    columns = _table_columns(conn, table_name)
    rows = list(rows)
    if not rows:
        return 0
    filtered = [
        {key: value for key, value in row.items() if key in columns}
        for row in rows
    ]
    fieldnames = list(dict.fromkeys(key for row in filtered for key in row))
    normalized = [
        {key: row.get(key) for key in fieldnames} for row in filtered
    ]
    conn.execute(
        sa.text(
            f"INSERT INTO {table_name} ({', '.join(fieldnames)}) VALUES "
            f"({', '.join(':' + key for key in fieldnames)})"
        ),
        normalized,
    )
    return len(normalized)


def ingest_staging(
    conn: sa.Connection,
    *,
    generation: str,
    rules_coverage: int | None = None,
    message_ids: list[str] | None = None,
    source_rows: int | None = None,
    run_id: str = "staging",
) -> RunReport:
    """Evaluate the full lane, a deterministic suffix, or named rows only.

    ``rows_read`` records the exact number of source rows fetched.  When
    ``message_ids`` is supplied and ``source_rows`` is already known, no
    table-wide count or scan is performed.
    """

    table = "source_message_old" if generation == "old" else "source_message_new"
    if source_rows is not None:
        total = source_rows
    elif message_ids is None:
        total = conn.scalar(sa.text(f"SELECT COUNT(*) FROM {table}"))
    else:
        total = None
    if message_ids is not None:
        raw_rows = _named_source_rows(conn, table, message_ids)
        rows_read = len(raw_rows)
    elif rules_coverage is not None and rules_coverage < total:
        raw_rows, rows_read = select_source_rows(
            conn,
            limit=rules_coverage,
            order_desc=True,
            generation=generation,
            table_name=table,
        )
    else:
        raw_rows, rows_read = select_source_rows(
            conn, generation=generation, table_name=table
        )
    report = RunReport(rows_read=rows_read)
    decisions: list[dict[str, Any]] = []
    accepted_rows: list[dict[str, Any]] = []
    archives: list[dict[str, Any]] = []
    existing_contract = _existing_contract_rows(
        conn, [str(raw["message_id"]) for raw in raw_rows]
    )
    report.contract_rows_read = len(existing_contract)
    for raw in raw_rows:
        source = source_mapping_from_staging(raw, generation=generation)
        evaluation = evaluate_source(source, transport_generation=generation)
        if evaluation.accepted:
            existing = existing_contract.get(str(raw["message_id"]))
            if existing is not None:
                evaluation = _reconcile_existing(existing, evaluation)
            if evaluation.accepted:
                accepted_rows.append(evaluation.row)
        report.add(str(raw["message_id"]), evaluation)
        decisions.append(
            {
                "message_id": str(raw["message_id"]),
                "disposition": evaluation.disposition.value,
                "reason": evaluation.reason,
                "detail": evaluation.detail,
                "field_errors": evaluation.field_errors,
                "whole_row_violations": evaluation.whole_row_violations,
            }
        )
        if evaluation.accepted:
            if generation == "old":
                archives.append(
                    {
                        "message_id": raw["message_id"],
                        "row_json": json.dumps(raw, sort_keys=True, default=str),
                        "amount_carriers": raw["amount_carriers"],
                        "currency_present": raw["currency_present"],
                        "row_version_present": raw["row_version_present"],
                        "native_carriers": raw["native_carriers"],
                    }
                )
        else:
            _insert_decision(conn, raw["message_id"], evaluation)
    if accepted_rows:
        conn.execute(
            sa.text(
                "INSERT INTO amount_contract (message_id, amount_minor, "
                "currency_code, row_version, source_row_version, "
                "superseded_amount_minor, superseded_currency) VALUES "
                "(:message_id, :amount_minor, :currency_code, :row_version, "
                ":source_row_version, :superseded_amount_minor, "
                ":superseded_currency) ON CONFLICT (message_id) DO UPDATE SET "
                "amount_minor = excluded.amount_minor, "
                "currency_code = excluded.currency_code, "
                "row_version = excluded.row_version, "
                "source_row_version = excluded.source_row_version, "
                "superseded_amount_minor = excluded.superseded_amount_minor, "
                "superseded_currency = excluded.superseded_currency "
                "WHERE amount_contract.row_version < excluded.row_version"
            ),
            accepted_rows,
        )
    if archives:
        conn.execute(
            sa.text(
                "INSERT INTO source_backup (backup_generation, message_id, "
                "row_json, amount_carriers, currency_present, "
                "row_version_present, native_carriers) VALUES "
                "('legacy', :message_id, :row_json, :amount_carriers, "
                ":currency_present, :row_version_present, :native_carriers) "
                "ON CONFLICT (message_id, backup_generation) DO NOTHING"
            ),
            archives,
        )
    conn.execute(
        sa.text(
            "INSERT INTO staging_run (run_id, started_at, finished_at, "
            "source_rows, rows_read, accepted, review, rejected, details_json) "
            "VALUES (:run_id, :started_at, :finished_at, :source_rows, "
            ":rows_read, :accepted, :review, :rejected, :details_json)"
        ),
        {
            "run_id": run_id,
            "started_at": _now(),
            "finished_at": _now(),
            "source_rows": total if total is not None else rows_read,
            "rows_read": rows_read,
            "accepted": report.accepted,
            "review": report.review,
            "rejected": report.rejected,
            "details_json": json.dumps(decisions, sort_keys=True),
        },
    )
    return report


def _named_source_rows(
    conn: sa.Connection, table: str, message_ids: list[str]
) -> list[dict[str, Any]]:
    chunk_size = 200
    rows: list[dict[str, Any]] = []
    for start in range(0, len(message_ids), chunk_size):
        chunk = message_ids[start : start + chunk_size]
        result = conn.execute(
            sa.text(
                f"SELECT * FROM {table} WHERE message_id IN ("
                + ",".join(f":id_{index}" for index in range(len(chunk)))
                + ")"
            ),
            {f"id_{index}": value for index, value in enumerate(chunk)},
        ).mappings()
        rows.extend(dict(row) for row in result)
    return rows


def _existing_contract_rows(
    conn: sa.Connection, message_ids: list[str]
) -> dict[str, dict[str, Any]]:
    if not message_ids:
        return {}
    rows: list[dict[str, Any]] = []
    chunk_size = 200
    for start in range(0, len(message_ids), chunk_size):
        chunk = message_ids[start : start + chunk_size]
        rows.extend(
            dict(row)
            for row in conn.execute(
                sa.text(
                    "SELECT * FROM amount_contract WHERE message_id IN ("
                    + ",".join(f":id_{index}" for index in range(len(chunk)))
                    + ")"
                ),
                {f"id_{index}": value for index, value in enumerate(chunk)},
            ).mappings()
        )
    return {str(row["message_id"]): row for row in rows}


def _reconcile_existing(
    existing: Mapping[str, Any], evaluation: Evaluation
) -> Evaluation:
    """An import may fill gaps, but must not regress a settled correction."""

    assert evaluation.row is not None
    row_version = int(existing["row_version"])
    if row_version == LEGACY_ROW_VERSION:
        return evaluation
    if existing["amount_minor"] == evaluation.row["amount_minor"] and (
        existing["currency_code"] == evaluation.row["currency_code"]
    ):
        return Evaluation(
            Disposition.ACCEPTED,
            "already_settled",
            f"existing correction at row version {row_version} agrees; "
            "import left it unchanged",
            row=dict(existing),
        )
    return Evaluation(
        Disposition.REVIEW,
        "corrected_row_conflict",
        "imported legacy value differs from the signed corrected row "
        f"({existing['amount_minor']} {existing['currency_code']} -> "
        f"{evaluation.row['amount_minor']} {evaluation.row['currency_code']}); "
        "manual reconciliation required",
    )


def _insert_decision(
    conn: sa.Connection,
    message_id: str,
    evaluation: Evaluation,
    correction_id: str | None = None,
) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO decision_log (correction_id, message_id, "
            "disposition, reason, detail, recorded_at) VALUES "
            "(:correction_id, :message_id, :disposition, :reason, :detail, "
            ":recorded_at)"
        ),
        {
            "correction_id": correction_id,
            "message_id": message_id,
            "disposition": evaluation.disposition.value,
            "reason": evaluation.reason,
            "detail": evaluation.detail,
            "recorded_at": _now(),
        },
    )


def stage_correction(
    conn: sa.Connection,
    *,
    correction_id: str,
    message_id: str,
    expected_row_version: int,
    payload: Mapping[str, Any],
    operator: str = "operator-17",
) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO correction_inbox (correction_id, message_id, "
            "expected_row_version, patch_json, operator, received_at) "
            "VALUES (:correction_id, :message_id, :expected_row_version, "
            ":patch_json, :operator, :received_at)"
        ),
        {
            "correction_id": correction_id,
            "message_id": message_id,
            "expected_row_version": expected_row_version,
            "patch_json": json.dumps(payload, sort_keys=True),
            "operator": operator,
            "received_at": _now(),
        },
    )


def apply_correction(
    conn: sa.Connection,
    *,
    correction_id: str,
    read_source_before: int,
) -> tuple[Evaluation, int]:
    inbox = conn.execute(
        sa.text("SELECT * FROM correction_inbox WHERE correction_id = :id"),
        {"id": correction_id},
    ).mappings().first()
    if inbox is None:
        raise KeyError(correction_id)
    current = conn.execute(
        sa.text("SELECT * FROM amount_contract WHERE message_id = :message_id"),
        {"message_id": inbox["message_id"]},
    ).mappings().first()
    if current is None:
        evaluation = Evaluation(
            Disposition.REJECTED,
            "target_missing",
            "correction target is not present in the settled contract",
        )
        _insert_decision(conn, inbox["message_id"], evaluation, correction_id)
        return evaluation, read_source_before
    payload, error = parse_payload(inbox["patch_json"])
    if error:
        evaluation = Evaluation(
            Disposition.REJECTED, "payload", error, field_errors=[error]
        )
        _insert_decision(conn, inbox["message_id"], evaluation, correction_id)
        return evaluation, read_source_before
    assert payload is not None
    evaluation = prepare_correction(
        payload,
        current,
        expected_row_version=inbox["expected_row_version"],
        operator=inbox["operator"],
    )
    if evaluation.accepted:
        assert evaluation.row is not None
        conn.execute(
            sa.text(
                "UPDATE amount_contract SET amount_minor = :amount_minor, "
                "currency_code = :currency_code, row_version = :row_version, "
                "superseded_amount_minor = :superseded_amount_minor, "
                "superseded_currency = :superseded_currency "
                "WHERE message_id = :message_id"
            ),
            evaluation.row,
        )
        conn.execute(
            sa.text(
                "INSERT INTO correction_audit (correction_id, message_id, "
                "previous_row_version, previous_amount_minor, "
                "previous_currency_code, amount_minor, currency_code, "
                "operator, recorded_at) VALUES (:correction_id, :message_id, "
                ":previous_row_version, :previous_amount_minor, "
                ":previous_currency_code, :amount_minor, :currency_code, "
                ":operator, :recorded_at)"
            ),
            {
                "correction_id": correction_id,
                "message_id": evaluation.row["message_id"],
                "previous_row_version": current["row_version"],
                "previous_amount_minor": current["amount_minor"],
                "previous_currency_code": current["currency_code"],
                "amount_minor": evaluation.row["amount_minor"],
                "currency_code": evaluation.row["currency_code"],
                "operator": inbox["operator"],
                "recorded_at": _now(),
            },
        )
    _insert_decision(conn, inbox["message_id"], evaluation, correction_id)
    return evaluation, read_source_before


def _upsert_contract(conn: sa.Connection, item: Mapping[str, Any]) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO amount_contract (message_id, amount_minor, "
            "currency_code, row_version, source_row_version, "
            "superseded_amount_minor, superseded_currency) VALUES "
            "(:message_id, :amount_minor, :currency_code, :row_version, "
            ":source_row_version, :superseded_amount_minor, "
            ":superseded_currency) ON CONFLICT (message_id) DO UPDATE SET "
            "amount_minor = excluded.amount_minor, "
            "currency_code = excluded.currency_code, "
            "row_version = excluded.row_version, "
            "source_row_version = excluded.source_row_version, "
            "superseded_amount_minor = excluded.superseded_amount_minor, "
            "superseded_currency = excluded.superseded_currency"
        ),
        dict(item),
    )


def stage_supplement(
    conn: sa.Connection,
    *,
    correction_id: str,
    message_id: str,
    expected_row_version: int,
    payload: Mapping[str, Any],
    operator: str = "supplement-operator",
    generation: str = "new",
) -> Evaluation:
    """Replace a same-ID source row, then revalidate it as a correction."""

    table = "source_message_new" if generation == "new" else "source_message_old"
    columns = _table_columns(conn, table)
    filtered = {key: value for key, value in payload.items() if key in columns}
    placeholders = ", ".join(":" + key for key in filtered)
    conn.execute(
        sa.text(
            f"INSERT INTO {table} ({', '.join(filtered)}) VALUES ({placeholders}) "
            f"ON CONFLICT (message_id) DO UPDATE SET "
            + ", ".join(
                f"{key} = excluded.{key}" for key in filtered if key != "message_id"
            )
        ),
        filtered,
    )
    evaluation = evaluate_source(
        source_mapping_from_staging(dict(filtered), generation=generation),
        transport_generation=generation,
    )
    existing = read_contract(conn, message_id)
    if evaluation.accepted and existing is None:
        _upsert_contract(conn, evaluation.row)
    elif evaluation.accepted:
        same_amount = existing["amount_minor"] == evaluation.row["amount_minor"]
        same_currency = (
            existing["currency_code"] == evaluation.row["currency_code"]
        )
        if not same_amount or not same_currency:
            evaluation = Evaluation(
                Disposition.REVIEW,
                "mixed_epoch_conflict",
                "same-ID declaration changes amount/currency "
                f"({existing['amount_minor']} {existing['currency_code']} -> "
                f"{evaluation.row['amount_minor']} "
                f"{evaluation.row['currency_code']}); "
                "manual reconciliation required",
            )
        else:
            preserved = dict(existing)
            preserved["source_row_version"] = evaluation.row["source_row_version"]
            _upsert_contract(conn, preserved)
            evaluation = Evaluation(
                Disposition.ACCEPTED,
                "supplement_agrees",
                "same-ID supplement agrees; contract row version "
                f"{existing['row_version']} preserved",
                row=preserved,
            )
    _insert_decision(conn, message_id, evaluation, correction_id)
    return evaluation


def apply_inbox(
    conn: sa.Connection,
    *,
    corrections: list[dict[str, Any]],
    run_id: str = "corrections",
) -> tuple[RunReport, int]:
    report = RunReport()
    rows_read = 0
    for item in corrections:
        stage_correction(
            conn,
            correction_id=item["correction_id"],
            message_id=item["message_id"],
            expected_row_version=item["expected_row_version"],
            payload=item["payload"],
        )
    for item in corrections:
        evaluation, rows_read = apply_correction(
            conn,
            correction_id=item["correction_id"],
            read_source_before=rows_read,
        )
        report.add(item["message_id"], evaluation)
    return report, rows_read


def read_contract(conn: sa.Connection, message_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        sa.text("SELECT * FROM amount_contract WHERE message_id = :id"),
        {"id": message_id},
    ).mappings().first()
    return dict(row) if row is not None else None


def read_contract_count(conn: sa.Connection) -> int:
    return int(conn.scalar(sa.text("SELECT COUNT(*) FROM amount_contract")))


def read_decision(conn: sa.Connection, message_id: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            sa.text(
                "SELECT * FROM decision_log WHERE message_id = :id "
                "ORDER BY decision_id"
            ),
            {"id": message_id},
        ).mappings()
    ]


def read_source_backup(
    conn: sa.Connection, message_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        sa.text(
            "SELECT * FROM source_backup WHERE message_id = :id "
            "AND backup_generation = 'legacy'"
        ),
        {"id": message_id},
    ).mappings().first()
    return dict(row) if row is not None else None


__all__ = [
    "apply_correction",
    "apply_inbox",
    "ingest_staging",
    "insert_rows",
    "read_contract",
    "read_contract_count",
    "read_decision",
    "read_source_backup",
    "stage_correction",
    "stage_supplement",
]
