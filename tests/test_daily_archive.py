"""Acceptance tests for the daily report archive."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from daily_archive import (
    AmbiguousCodeError,
    Archive,
    InvalidCursorError,
    PageRequest,
    SourceIdentity,
)

REPORT_ID = "daily-2026-12-12"

REPORT = {
    "report_id": REPORT_ID,
    "items": [
        {"item_id": "N-A", "category": "numeric", "code": 2},
        {"item_id": "N-B", "category": "numeric", "code": "02"},
        {"item_id": "N-C", "category": "numeric", "code": 10},
        {"item_id": "N-D", "category": "numeric", "code": None},
        {"item_id": "T-A", "category": "text", "code": "10"},
        {"item_id": "T-B", "category": "text", "code": "2"},
        {"item_id": "T-C", "category": "text", "code": None},
        {"item_id": "U-1", "category": "unconfirmed", "code": 42},
    ],
}


@pytest.fixture()
def archive() -> Archive:
    with Archive() as store:
        assert store.archive_report(REPORT) == 8
        yield store


def ids(items: tuple) -> list[str]:
    return [item.item_id for item in items]


def test_pages_follow_numeric_then_text_and_missing_last(archive: Archive) -> None:
    first = archive.page_after(REPORT_ID, None, limit=2)
    second = archive.page_after(REPORT_ID, first.continuation.item_id, limit=2)
    third = archive.page_after(REPORT_ID, second.continuation.item_id, limit=2)
    fourth = archive.page_after(REPORT_ID, third.continuation.item_id, limit=2)

    assert ids(first.items) == ["N-A", "N-B"]
    assert ids(second.items) == ["N-C", "N-D"]
    assert ids(third.items) == ["T-A", "T-B"]
    assert ids(fourth.items) == ["T-C"]
    assert fourth.has_next is False
    assert first.total == 7


def test_numeric_equality_is_by_value_not_text(archive: Archive) -> None:
    item = archive.item_at("N-B", report_id=REPORT_ID)
    assert item.raw == "02"
    assert item.raw_type.value == "string"
    assert item.display == "02"
    assert item.sort_key == 2

    numeric_a = archive.item_at("N-A", report_id=REPORT_ID)
    assert numeric_a.raw == 2
    assert numeric_a.raw_type.value == "number"
    assert numeric_a.sort_key == 2


def test_original_numbers_sort_before_textual_digits(archive: Archive) -> None:
    numeric = archive.item_at("N-C", report_id=REPORT_ID)
    text = archive.item_at("T-A", report_id=REPORT_ID)
    assert numeric.sort_key == 10
    assert text.sort_key == "10"

    page = archive.page(REPORT_ID, PageRequest(limit=2))
    assert ids(page.items) == ["N-A", "N-B"]


def test_locator_neighbors_cross_same_code_and_region(archive: Archive) -> None:
    from_b = archive.neighbors(SourceIdentity(REPORT_ID, "N-B"), limit=10)
    assert ids(from_b["before"]) == ["N-A"]
    assert ids(from_b["after"])[:2] == ["N-C", "N-D"]

    from_d = archive.neighbors(SourceIdentity(REPORT_ID, "N-D"), limit=10)
    assert ids(from_d["after"])[:1] == ["T-A"]


def test_display_code_two_lists_both_items_and_refuses_to_pick(
    archive: Archive,
) -> None:
    matches = archive.find_by_display("2", report_id=REPORT_ID)
    assert ids(matches) == ["N-A", "T-B"]
    assert [item.raw for item in matches] == [2, "2"]

    with pytest.raises(AmbiguousCodeError) as raised:
        archive.locate(REPORT_ID, display_code="2")
    assert raised.value.item_ids == ("N-A", "T-B")

    with pytest.raises(AmbiguousCodeError):
        archive.find_by_display("2", report_id=REPORT_ID, require_unique=True)


def test_same_display_code_within_one_region_is_listed_twice(
    tmp_path: Path,
) -> None:
    with Archive() as store:
        store.archive_report(
            {
                "report_id": REPORT_ID,
                "items": [
                    {"item_id": "N-A", "category": "numeric", "code": 2},
                    {"item_id": "N-B", "category": "numeric", "code": 2.0},
                ],
            }
        )
        matches = store.find_by_display("2", report_id=REPORT_ID)
        assert ids(matches) == ["N-A", "N-B"]
        assert [item.raw for item in matches] == [2, 2.0]
        assert [item.sort_key for item in matches] == [2, 2]
        with pytest.raises(AmbiguousCodeError) as raised:
            store.locate(REPORT_ID, display_code="2")
        assert raised.value.item_ids == ("N-A", "N-B")


def test_text_values_sort_lexicographically(archive: Archive) -> None:
    entries = [
        {"item_id": "T-X", "category": "text", "code": "10"},
        {"item_id": "T-Y", "category": "text", "code": "2"},
    ]
    with Archive() as store:
        store.archive_report({"report_id": REPORT_ID, "items": entries})
        page = store.page_after(REPORT_ID, None, limit=10)
        assert ids(page.items) == ["T-X", "T-Y"]


def test_reports_are_isolated(tmp_path: Path) -> None:
    with Archive() as store:
        store.archive_report(
            {
                "report_id": "other",
                "items": [{"item_id": "N-A", "category": "numeric", "code": 9}],
            }
        )
        store.archive_report(REPORT)
        other = store.page_after("other", None, limit=10)
        assert ids(other.items) == ["N-A"]
        assert other.items[0].sort_key == 9
        main = store.page_after(REPORT_ID, None, limit=10)
        assert main.items[0].sort_key == 2


def test_missing_codes_keep_null_and_empty_display(archive: Archive) -> None:
    for item_id in ("N-D", "T-C"):
        item = archive.item_at(item_id, report_id=REPORT_ID)
        assert item.raw is None
        assert item.raw_type.value == "null"
        assert item.display == ""
        assert item.missing is True


def test_unconfirmed_item_is_addressable_but_not_sorted(archive: Archive) -> None:
    item = archive.item_at("U-1", report_id=REPORT_ID)
    assert item.category == "unconfirmed"
    assert item.category_status == "pending"
    assert item.raw == 42
    assert item.display == "42"
    assert item.partition is None
    assert item.is_sorted is False
    assert item.item_no == "U-1"
    assert item.original_code == 42
    assert item.display_code == "42"

    page = archive.page_after(REPORT_ID, None, limit=100)
    assert "U-1" not in ids(page.items)
    assert page.total == 7

    with pytest.raises(Exception):
        archive.neighbors(SourceIdentity(REPORT_ID, "U-1"))


def test_unconfirmed_item_is_found_by_display_code() -> None:
    with Archive() as store:
        store.archive_report(
            {
                "report_id": REPORT_ID,
                "items": [
                    {"item_id": "U-1", "category": "pending", "code": "2"},
                ],
            }
        )
        matches = store.find_by_display("2", report_id=REPORT_ID)
        assert ids(matches) == ["U-1"]
        assert matches[0].category_status == "pending"


def test_every_read_row_has_full_provenance(archive: Archive) -> None:
    page = archive.page_after(REPORT_ID, None, limit=2)
    payload = page.to_dict()
    for row in payload["items"] + payload["before"] + payload["after"]:
        assert {"item_id", "category", "raw", "display"} <= set(row)

    mixed = archive.item_at("N-B", report_id=REPORT_ID).to_dict()
    assert mixed["raw"] == "02"
    assert mixed["display"] == "02"

    pending = archive.item_at("U-1", report_id=REPORT_ID).to_dict()
    assert pending["category_status"] == "pending"
    assert pending["raw"] == 42


def test_raw_scalar_types_survive_storage_round_trip(tmp_path: Path) -> None:
    database = tmp_path / "roundtrip.sqlite3"
    with Archive(database) as store:
        store.archive_report(REPORT)

    with Archive(database) as reopened:
        numeric = reopened.item_at("N-A", report_id=REPORT_ID)
        text = reopened.item_at("N-B", report_id=REPORT_ID)
        missing = reopened.item_at("N-D", report_id=REPORT_ID)
        assert numeric.raw == 2 and isinstance(numeric.raw, int)
        assert text.raw == "02" and isinstance(text.raw, str)
        assert missing.raw is None
        assert missing.display == ""
        assert numeric.display_code == "2"
        assert text.display_code == "02"


def test_cursor_round_trips_and_is_report_scoped(archive: Archive) -> None:
    identity = SourceIdentity(REPORT_ID, "N-A")
    token = identity.encode()
    assert SourceIdentity.decode(token) == identity

    with pytest.raises(InvalidCursorError):
        SourceIdentity.decode("not a cursor")

    with pytest.raises(InvalidCursorError):
        archive.page(
            REPORT_ID, PageRequest(after=SourceIdentity("other-report", "N-A"))
        )


def test_repeated_page_reads_are_stable(archive: Archive) -> None:
    cursor = SourceIdentity(REPORT_ID, "N-B")
    first = archive.page(REPORT_ID, PageRequest(limit=2, after=cursor))
    second = archive.page(REPORT_ID, PageRequest(limit=2, after=cursor))
    assert ids(first.items) == ids(second.items) == ["N-C", "N-D"]
    assert first.continuation == second.continuation


def test_reingesting_replaces_only_that_report(archive: Archive) -> None:
    archive.archive_report(
        {
            "report_id": REPORT_ID,
            "items": [{"item_id": "N-A", "category": "numeric", "code": 3}],
        }
    )
    assert archive.count(REPORT_ID) == 1
    with pytest.raises(KeyError):
        archive.item_at("N-B", report_id=REPORT_ID)


def test_late_locator_stays_cheap_at_200k(tmp_path: Path) -> None:
    database = tmp_path / "archive.sqlite3"
    with Archive(database) as store:
        items = [
            {"item_id": f"N-{index:06d}", "category": "numeric", "code": index}
            for index in range(200_000)
        ]
        store.archive_report({"report_id": REPORT_ID, "items": items})

        found = store.neighbors(SourceIdentity(REPORT_ID, "N-199985"), limit=10)
        assert ids(found["before"])[-1] == "N-199984"
        assert ids(found["after"])[0] == "N-199986"
        assert len(found["before"]) == len(found["after"]) == 10
        assert found["read_stats"].vm_steps <= 8_000
        assert found["read_stats"].source_rows <= 64
        assert found["read_stats"].cursor_region == "numeric"
        assert found["read_stats"].anchor_item_id == "N-199985"

        page = store.page_after(REPORT_ID, "N-199990", limit=2)
        assert ids(page.items) == ["N-199991", "N-199992"]
        assert page.has_next is True
        next_page = store.page_after(
            REPORT_ID, page.continuation.item_id, limit=2
        )
        assert ids(next_page.items) == ["N-199993", "N-199994"]


def test_page_read_stats_are_bounded(archive: Archive) -> None:
    page = archive.page_after(REPORT_ID, "N-B", limit=2)
    assert page.read_stats.vm_steps <= 8_000
    assert page.read_stats.source_rows <= 64
    assert page.read_stats.cursor_region == "numeric"


def test_schema_uses_indexes_not_table_scans(archive: Archive) -> None:
    plan = archive._connection.execute(
        "EXPLAIN QUERY PLAN SELECT item_id FROM items WHERE report_id = ? "
        "AND in_sort = 1 AND (partition, missing, sort_number, sort_text, "
        "item_id) > (?, ?, ?, ?, ?) "
        "ORDER BY partition, missing, sort_number, sort_text, item_id LIMIT 10",
        (REPORT_ID, 0, 0, 2, "", "N-B"),
    ).fetchall()
    assert any("USING COVERING INDEX" in row["detail"] for row in plan)
    assert not any("SCAN items" in row["detail"] for row in plan)


def test_cli_round_trip(tmp_path: Path) -> None:
    database = tmp_path / "cli.sqlite3"
    report_file = tmp_path / "report.json"
    report_file.write_text(json.dumps(REPORT, ensure_ascii=False), encoding="utf-8")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "daily_archive.cli",
                "--db",
                str(database),
                *args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    ingested = run("ingest", str(report_file))
    assert ingested.returncode == 0, ingested.stderr
    assert json.loads(ingested.stdout) == {"archived_items": 8}

    found = run("find", "2", "--report-id", REPORT_ID)
    assert found.returncode == 0, found.stderr
    assert [item["item_id"] for item in json.loads(found.stdout)["items"]] == [
        "N-A",
        "T-B",
    ]

    shown = run("show", "U-1", "--report-id", REPORT_ID)
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["category_status"] == "pending"

    page = run("page", "--report-id", REPORT_ID, "--after", "N-B", "--limit", "2")
    assert page.returncode == 0, page.stderr
    payload = json.loads(page.stdout)
    assert [item["item_id"] for item in payload["items"]] == ["N-C", "N-D"]
    assert payload["previous"] is not None
    assert payload["next"] is not None
