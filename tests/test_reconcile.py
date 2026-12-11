import json
import sqlite3

import pytest

from reconcile import (
    DuplicateIssueError,
    LedgerDatabase,
    ProvenanceMismatchError,
    ReconcileError,
    attach_database,
    build_ledger,
    effective_daily_database,
    explain_daily,
    export_issue_file,
    issue_fingerprint,
    list_daily_objects,
    reopen_file,
    source_select,
    source_set_fingerprint,
    verify_issue,
)
from reconcile.cli import main as cli_main

OFFICIAL = "official-ledger"
COMPARISON = "comparison-ledger"
DAY = "2026-12-12"


def _build_official(path):
    ledger = build_ledger(path, OFFICIAL)
    ledger.book("OFF-001", DAY + "T09:00", "confirmed", 4)
    ledger.book("OFF-002", DAY + "T10:00", "confirmed", 6)
    return ledger


def _build_comparison(path):
    ledger = build_ledger(path, COMPARISON)
    ledger.book("CMP-001", DAY + "T09:30", "confirmed", 7)
    ledger.book("CMP-002", DAY + "T10:30", "estimated", 3)
    return ledger


def test_equal_totals_have_distinct_sources(tmp_path):
    official = _build_official(tmp_path / "official.db")
    comparison = _build_comparison(tmp_path / "comparison.db")

    assert official.daily_total() == 10
    assert comparison.daily_total() == 10

    official_rows = official.daily_rows()
    comparison_rows = comparison.daily_rows()
    assert {row.status for row in official_rows} == {"confirmed"}
    assert {row.status for row in comparison_rows} == {"confirmed", "estimated"}
    assert [row.entry_id for row in official_rows] == ["OFF-001", "OFF-002"]
    assert [row.entry_id for row in comparison_rows] == ["CMP-001", "CMP-002"]

    assert source_set_fingerprint(official_rows) != source_set_fingerprint(
        comparison_rows
    )
    official.close()
    comparison.close()


def test_daily_view_is_the_single_query_entry_point(tmp_path):
    official = _build_official(tmp_path / "official.db")
    schema = official.connection.execute(
        "SELECT type, sql FROM sqlite_schema WHERE name = 'daily'"
    ).fetchone()
    assert schema["type"] == "view"
    assert schema["sql"] == source_select()
    entries = [
        row["entry_id"]
        for row in official.connection.execute("SELECT * FROM daily")
    ]
    assert entries == ["OFF-001", "OFF-002"]
    official.close()


def test_published_issue_is_immutable_when_more_rows_are_booked(tmp_path):
    db_path = tmp_path / "official.db"
    official = _build_official(db_path)
    first = official.publish_issue("R-2026-12-12", DAY + "T11:00")

    assert first.version == 1
    assert first.total == 10
    assert first.row_count == 2
    assert first.database_name == OFFICIAL
    assert [row.entry_id for row in first.source_rows] == ["OFF-001", "OFF-002"]
    assert all(row.rowid > 0 for row in first.source_rows)

    official.book("OFF-003", DAY + "T11:30", "confirmed", 2)
    assert official.daily_total() == 12

    old_report = official.load_issue("R-2026-12-12", 1)
    assert old_report.total == 10
    assert old_report.row_count == 2
    assert [row.entry_id for row in old_report.source_rows] == [
        "OFF-001",
        "OFF-002",
    ]

    second = official.publish_issue("R-2026-12-12", DAY + "T12:00")
    assert second.version == 2
    assert second.total == 12
    assert second.row_count == 3
    assert [row.entry_id for row in second.source_rows] == [
        "OFF-001",
        "OFF-002",
        "OFF-003",
    ]
    official.close()


def test_duplicate_issue_version_is_rejected(tmp_path):
    official = _build_official(tmp_path / "official.db")
    official.publish_issue("R-1", DAY + "T11:00")
    with pytest.raises(DuplicateIssueError):
        official.publish_issue("R-1", DAY + "T11:05", version=1)
    official.close()


def test_export_and_reopen_round_trip(tmp_path):
    db_path = tmp_path / "official.db"
    export_path = tmp_path / "exports" / "official-v1.json"
    official = _build_official(db_path)
    issue = official.publish_issue("R-2026-12-12", DAY + "T11:00")
    export_issue_file(official, issue.issue_code, issue.version, export_path)
    official.close()

    raw = json.loads(export_path.read_text(encoding="utf-8"))
    assert raw["database_name"] == OFFICIAL
    assert raw["total"] == 10
    assert {row["entry_id"] for row in raw["source_rows"]} == {
        "OFF-001",
        "OFF-002",
    }

    reopened = reopen_file(export_path)
    assert reopened == issue
    assert reopened.source_rows == issue.source_rows


def test_both_exports_reopen_to_same_named_view_but_distinct_sources(tmp_path):
    official = _build_official(tmp_path / "official.db")
    comparison = _build_comparison(tmp_path / "comparison.db")
    official.publish_issue("R-2026-12-12", DAY + "T11:00")
    comparison.publish_issue("R-2026-12-12", DAY + "T11:00")
    official_path = tmp_path / "official-v1.json"
    comparison_path = tmp_path / "comparison-v1.json"
    export_issue_file(official, "R-2026-12-12", 1, official_path)
    export_issue_file(comparison, "R-2026-12-12", 1, comparison_path)
    official.close()
    comparison.close()

    reopened_official = reopen_file(official_path)
    reopened_comparison = reopen_file(comparison_path)

    assert reopened_official.view_name == "daily"
    assert reopened_comparison.view_name == "daily"
    assert reopened_official.total == reopened_comparison.total == 10
    assert reopened_official.database_name == OFFICIAL
    assert reopened_comparison.database_name == COMPARISON
    assert [row.entry_id for row in reopened_official.source_rows] == [
        "OFF-001",
        "OFF-002",
    ]
    assert [row.entry_id for row in reopened_comparison.source_rows] == [
        "CMP-001",
        "CMP-002",
    ]
    assert reopened_official.fingerprint != reopened_comparison.fingerprint
    assert (
        reopened_official.source_rows[0].rowid
        == reopened_comparison.source_rows[0].rowid
        == 1
    )


def test_verify_export_against_its_own_database(tmp_path):
    db_path = tmp_path / "official.db"
    export_path = tmp_path / "official-v1.json"
    official = _build_official(db_path)
    issue = official.publish_issue("R-2026-12-12", DAY + "T11:00")
    export_issue_file(official, issue.issue_code, issue.version, export_path)
    official.close()

    result = verify_issue(reopen_file(export_path))
    assert result["ok"] is True
    assert result["database_name"] == OFFICIAL
    assert result["total"] == 10
    assert [row["entry_id"] for row in result["source_rows"]] == [
        "OFF-001",
        "OFF-002",
    ]


def test_comparison_cannot_source_the_official_report_even_at_equal_twelve(tmp_path):
    official_path = tmp_path / "official.db"
    comparison_path = tmp_path / "comparison.db"
    export_path = tmp_path / "official-v1.json"

    official = _build_official(official_path)
    old_issue = official.publish_issue("R-2026-12-12", DAY + "T11:00")
    export_issue_file(
        official, old_issue.issue_code, old_issue.version, export_path
    )
    official.book("OFF-003", DAY + "T11:30", "confirmed", 2)
    official.publish_issue("R-2026-12-12", DAY + "T12:00")
    official.close()

    comparison = _build_comparison(comparison_path)
    comparison.publish_issue("R-2026-12-12", DAY + "T11:00")
    comparison.book("CMP-003", DAY + "T11:30", "confirmed", 2)
    comparison.publish_issue("R-2026-12-12", DAY + "T12:00")
    assert comparison.daily_total() == 12
    comparison.close()

    with pytest.raises(ProvenanceMismatchError):
        verify_issue(reopen_file(export_path), database_path=comparison_path)

    comparison_export = tmp_path / "comparison-v1.json"
    comparison = LedgerDatabase(comparison_path)
    export_issue_file(
        comparison, "R-2026-12-12", 1, comparison_export
    )
    comparison.close()
    with pytest.raises(ProvenanceMismatchError):
        verify_issue(
            reopen_file(comparison_export), database_path=official_path
        )


def test_verify_fails_when_database_has_no_matching_issue(tmp_path):
    official = _build_official(tmp_path / "official.db")
    issue = official.publish_issue("R-2026-12-12", DAY + "T11:00")
    export_path = tmp_path / "official-v1.json"
    export_issue_file(
        official, issue.issue_code, issue.version, export_path
    )
    official.close()

    build_ledger(tmp_path / "fresh.db", OFFICIAL)
    with pytest.raises(ProvenanceMismatchError):
        verify_issue(
            reopen_file(export_path), database_path=tmp_path / "fresh.db"
        )


def test_verify_detects_tampered_underlying_row(tmp_path):
    db_path = tmp_path / "official.db"
    export_path = tmp_path / "official-v1.json"
    official = _build_official(db_path)
    issue = official.publish_issue("R-2026-12-12", DAY + "T11:00")
    export_issue_file(official, issue.issue_code, issue.version, export_path)
    official.close()

    tampered = sqlite3.connect(db_path)
    tampered.execute(
        "UPDATE ledger_entries SET amount = 99 WHERE entry_id = 'OFF-001'"
    )
    tampered.commit()
    tampered.close()

    with pytest.raises(ProvenanceMismatchError):
        verify_issue(reopen_file(export_path))


def test_fingerprints_bind_name_version_and_rows(tmp_path):
    official = _build_official(tmp_path / "official.db")
    comparison = _build_comparison(tmp_path / "comparison.db")
    rows = official.daily_rows()

    first = issue_fingerprint(OFFICIAL, "R-1", 1, rows)
    same = issue_fingerprint(OFFICIAL, "R-1", 1, rows)
    other_version = issue_fingerprint(OFFICIAL, "R-1", 2, rows)
    other_name = issue_fingerprint(COMPARISON, "R-1", 1, rows)

    assert first == same
    assert first != other_version
    assert first != other_name
    official.close()
    comparison.close()


def test_attached_databases_with_same_named_daily_are_disambiguated(tmp_path):
    official_path = tmp_path / "official.db"
    comparison_path = tmp_path / "comparison.db"
    official = _build_official(official_path)
    comparison = _build_comparison(comparison_path)
    official.close()
    comparison.close()

    connection, attached = attach_database(
        official_path, comparison_path, schema_name="peer"
    )
    try:
        objects = list_daily_objects(connection)
        assert {obj.schema_name for obj in objects} == {"main", "peer"}
        assert all(obj.daily_type == "view" for obj in objects)
        assert {obj.file_path for obj in objects} == {
            str(official_path),
            str(comparison_path),
        }

        effective = effective_daily_database(connection)
        assert effective.schema_name == "main"
        assert effective.file_path == str(official_path)

        explanation = explain_daily(connection)
        assert explanation["effective_schema"] == "main"
        assert len(explanation["candidates"]) == 2

        unqualified = [
            row["entry_id"]
            for row in connection.execute(
                "SELECT entry_id FROM daily ORDER BY entry_id"
            )
        ]
        qualified = [
            row["entry_id"]
            for row in connection.execute(
                "SELECT entry_id FROM peer.daily ORDER BY entry_id"
            )
        ]
        assert unqualified == ["OFF-001", "OFF-002"]
        assert qualified == ["CMP-001", "CMP-002"]
        assert attached.has_daily is True
    finally:
        connection.close()

    reverse, _ = attach_database(comparison_path, official_path, schema_name="peer")
    try:
        assert effective_daily_database(reverse).file_path == str(comparison_path)
        assert [
            row["entry_id"]
            for row in reverse.execute("SELECT entry_id FROM daily ORDER BY entry_id")
        ] == ["CMP-001", "CMP-002"]
    finally:
        reverse.close()


def test_effective_daily_requires_at_least_one_object(tmp_path):
    empty = tmp_path / "empty.db"
    connection = sqlite3.connect(empty)
    try:
        with pytest.raises(ReconcileError):
            effective_daily_database(connection)
    finally:
        connection.close()


def test_cli_end_to_end(tmp_path, capsys):
    official_path = tmp_path / "official.db"
    comparison_path = tmp_path / "comparison.db"
    export_path = tmp_path / "official-v1.json"

    assert cli_main(["build", "--db", str(official_path), "--name", OFFICIAL]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["database_name"] == OFFICIAL
    assert payload["view_name"] == "daily"

    assert (
        cli_main(
            [
                "book",
                "--db",
                str(official_path),
                "--entry",
                "OFF-001",
                "--at",
                DAY + "T09:00",
                "--status",
                "confirmed",
                "--amount",
                "4",
            ]
        )
        == 0
    )
    assert (
        cli_main(
            [
                "book",
                "--db",
                str(official_path),
                "--entry",
                "OFF-002",
                "--at",
                DAY + "T10:00",
                "--status",
                "confirmed",
                "--amount",
                "6",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert cli_main(["daily", "--db", str(official_path)]) == 0
    daily_payload = json.loads(capsys.readouterr().out)
    assert daily_payload["total"] == 10

    assert (
        cli_main(
            [
                "publish",
                "--db",
                str(official_path),
                "--issue",
                "R-2026-12-12",
                "--at",
                DAY + "T11:00",
                "--export",
                str(export_path),
            ]
        )
        == 0
    )
    published = json.loads(capsys.readouterr().out)
    assert published["total"] == 10
    assert published["export_file"] == str(export_path)

    assert cli_main(["reopen", "--file", str(export_path)]) == 0
    reopened = json.loads(capsys.readouterr().out)
    assert reopened["database_name"] == OFFICIAL

    assert cli_main(["verify", "--file", str(export_path)]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["ok"] is True

    cli_main(["build", "--db", str(comparison_path), "--name", COMPARISON])
    cli_main(
        [
            "book",
            "--db",
            str(comparison_path),
            "--entry",
            "CMP-001",
            "--at",
            DAY + "T09:30",
            "--status",
            "confirmed",
            "--amount",
            "7",
        ]
    )
    cli_main(
        [
            "book",
            "--db",
            str(comparison_path),
            "--entry",
            "CMP-002",
            "--at",
            DAY + "T10:30",
            "--status",
            "estimated",
            "--amount",
            "3",
        ]
    )
    capsys.readouterr()

    assert (
        cli_main(
            [
                "attach",
                "--main",
                str(official_path),
                "--peer",
                str(comparison_path),
            ]
        )
        == 0
    )
    attached_payload = json.loads(capsys.readouterr().out)
    assert attached_payload["effective"]["schema_name"] == "main"
    assert len(attached_payload["daily_objects"]) == 2
    assert attached_payload["unqualified_daily_total"] == 10

    assert (
        cli_main(
            ["verify", "--file", str(export_path), "--db", str(comparison_path)]
        )
        == 2
    )


def test_cli_explain_lists_stored_provenance(tmp_path, capsys):
    official_path = tmp_path / "official.db"
    official = _build_official(official_path)
    official.publish_issue("R-2026-12-12", DAY + "T11:00")
    official.close()

    assert (
        cli_main(
            [
                "explain",
                "--db",
                str(official_path),
                "--issue",
                "R-2026-12-12",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["database_name"] == OFFICIAL
    assert payload["version"] == 1
    assert payload["source_sql"] == source_select()
    assert [row["rowid"] for row in payload["source_rows"]] == [1, 2]
