import json
import sqlite3

import pytest

from sqlite_utils import Database
from sqlite_utils.daily_report import EventPartition, compile_daily_report


STATIONS = [
    {"station": "alpha", "name": "Alpha", "operating": 1},
    {"station": "beta", "name": "Beta", "operating": 1},
    {"station": "gamma", "name": "Gamma", "operating": 1},
    {"station": "delta", "name": "Delta", "operating": 1},
    {"station": "solo", "name": "Solo", "operating": 1},
    {"station": "closed", "name": "Closed", "operating": 0},
]


def _make_partition(path, rows, time_index="idx_time", event_index="idx_event"):
    partition = Database(path)
    partition["events"].insert_all(rows)
    partition["events"].create_index(["event_time"], index_name=time_index)
    partition["events"].create_index(
        ["event_no", "revision"], index_name=event_index
    )
    partition.close()


@pytest.fixture
def report_databases(tmpdir):
    main_path = str(tmpdir / "main.db")
    p1_path = str(tmpdir / "new-a.db")
    p2_path = str(tmpdir / "new-b.db")

    main = Database(main_path)
    main["stations"].insert_all(STATIONS, pk="station")

    _make_partition(
        p1_path,
        [
            # Event 7 starts in the window at 11.
            {
                "event_no": 7,
                "revision": 1,
                "event_time": 11,
                "station": "alpha",
                "amount": 100,
            },
            # Event 8 is resent twice with the same revision and values.
            {
                "event_no": 8,
                "revision": 1,
                "event_time": 12,
                "station": "gamma",
                "amount": 50,
            },
            {
                "event_no": 8,
                "revision": 1,
                "event_time": 12,
                "station": "gamma",
                "amount": 50,
            },
            {
                "event_no": 10,
                "revision": 1,
                "event_time": 15,
                "station": "alpha",
                "amount": 100,
            },
            {
                "event_no": 11,
                "revision": 1,
                "event_time": 16,
                "station": "beta",
                "amount": 100,
            },
            {
                "event_no": 12,
                "revision": 1,
                "event_time": 14,
                "station": "closed",
                "amount": 999,
            },
        ],
        time_index="idx_time_p1",
        event_index="idx_event_p1",
    )
    _make_partition(
        p2_path,
        [
            # Event 7 revision 2 moves the event to 20, outside [10, 20).
            {
                "event_no": 7,
                "revision": 2,
                "event_time": 20,
                "station": "beta",
                "amount": 200,
            },
            {
                "event_no": 9,
                "revision": 1,
                "event_time": 13,
                "station": "beta",
                "amount": 100,
            },
        ],
        time_index="idx_time_p2",
        event_index="idx_event_p2",
    )

    main.attach("p1", p1_path)
    main.attach("p2", p2_path)
    yield {
        "db": main,
        "main_path": main_path,
        "p1_path": p1_path,
        "p2_path": p2_path,
        "partitions": [EventPartition("p1"), EventPartition("p2")],
    }
    main.close()


def _attach_reference(connection, index, path):
    escaped = str(path).replace("'", "''")
    connection.execute(f"attach database '{escaped}' as reference_{index}")


def _reference_report(
    main_path,
    partition_paths,
    start,
    end,
    revision,
    limit=None,
    offset=0,
):
    """
    A deliberately unoptimized reference: read every partition, dedupe
    resent facts, select the latest revision per event, then filter the
    window and aggregate stations. Used to independently verify the report.
    """
    connection = sqlite3.connect(main_path)
    for index, path in enumerate(partition_paths):
        _attach_reference(connection, index, path)
    union_parts = []
    for index in range(len(partition_paths)):
        union_parts.append(
            f"select event_no, revision, event_time, station, amount, "
            f"{index} as partition_order "
            f"from reference_{index}.events where revision <= ?"
        )
    union_sql = " union all ".join(union_parts)
    sql = f"""
    with all_facts as (
        {union_sql}
    ), distinct_facts as (
        select distinct event_no, revision, event_time, station, amount, partition_order
        from all_facts
    ), ranked as (
        select f.*, (
            select max(inner.revision)
            from distinct_facts as inner
            where inner.event_no = f.event_no
        ) as latest_revision
        from distinct_facts as f
    ), windowed as (
        select event_no, revision, event_time, station, amount
        from ranked
        where revision = latest_revision
          and event_time >= ?
          and event_time < ?
    ), totals as (
        select s.station, coalesce(sum(w.amount), 0) as amount
        from stations s
        left join windowed w on w.station = s.station
        where s.operating = 1
        group by s.station
    )
    select station, amount
    from totals
    order by amount desc, station asc
    limit ? offset ?
    """
    cursor = connection.execute(
        sql,
        (revision,) * len(partition_paths)
        + (start, end, -1 if limit is None else limit, offset),
    )
    rows = [{"station": station, "amount": amount} for station, amount in cursor]
    connection.close()
    return rows


def _report_rows(db, partitions, start, end, revision, limit=None, offset=0):
    return db.daily_report(
        partitions=partitions,
        start=start,
        end=end,
        revision=revision,
        limit=limit,
        offset=offset,
    )


def test_revision_amounts_ties_and_adjacent_pages(report_databases):
    db = report_databases["db"]
    partitions = report_databases["partitions"]
    main_path = report_databases["main_path"]
    paths = [report_databases["p1_path"], report_databases["p2_path"]]

    expected_revision_1 = [
        {"station": "alpha", "amount": 200},
        {"station": "beta", "amount": 200},
        {"station": "gamma", "amount": 50},
        {"station": "delta", "amount": 0},
        {"station": "solo", "amount": 0},
    ]
    expected_revision_2 = [
        {"station": "beta", "amount": 200},
        {"station": "alpha", "amount": 100},
        {"station": "gamma", "amount": 50},
        {"station": "delta", "amount": 0},
        {"station": "solo", "amount": 0},
    ]

    for revision, expected in ((1, expected_revision_1), (2, expected_revision_2)):
        actual = _report_rows(db, partitions, 10, 20, revision)
        assert actual == expected
        assert actual == _reference_report(main_path, paths, 10, 20, revision)

    # Adjacent pages: page 0 and page 1 partition the sorted result without
    # duplicates or missing rows, including the tied zero-amount stations.
    all_rows = _reference_report(main_path, paths, 10, 20, 1)
    pages = [
        _report_rows(db, partitions, 10, 20, 1, limit=2, offset=0),
        _report_rows(db, partitions, 10, 20, 1, limit=2, offset=2),
        _report_rows(db, partitions, 10, 20, 1, limit=2, offset=4),
    ]
    assert [row for page in pages for row in page] == all_rows
    assert pages[0] == [
        {"station": "alpha", "amount": 200},
        {"station": "beta", "amount": 200},
    ]
    assert pages[1] == [
        {"station": "gamma", "amount": 50},
        {"station": "delta", "amount": 0},
    ]
    assert pages[2] == [{"station": "solo", "amount": 0}]
    # Ties are broken by station name ascending: alpha before beta, delta
    # before solo.
    assert pages[0][0]["station"] == "alpha"
    assert pages[0][1]["station"] == "beta"
    assert pages[1][1]["station"] == "delta"

    # Revision 2 excludes event 7 because its latest fact moved to time 20.
    assert _reference_report(main_path, paths, 10, 20, 2) == expected_revision_2


def _query_plan(db, query):
    rows = db.execute("explain query plan " + query.sql, query.params).fetchall()
    details = []
    for row in rows:
        # Some SQLite versions include a "not used" note before the detail
        detail = row[-1]
        if isinstance(detail, str) and detail.startswith("not used"):
            detail = str(row[2])
        details.append(detail)
    return details


def test_correction_in_old_partition_uses_event_number_index(
    report_databases, tmpdir
):
    db = report_databases["db"]
    main_path = report_databases["main_path"]
    p1_path = report_databases["p1_path"]
    p2_path = report_databases["p2_path"]
    old_path = str(tmpdir / "old.db")

    old_rows = [
        {
            "event_no": 1000 + number,
            "revision": 1,
            "event_time": number % 10,
            "station": "alpha" if number % 2 else "gamma",
            "amount": 1,
        }
        for number in range(5000)
    ]
    # Event 8's second revision lives in the non-overlapping old partition.
    # Its event time of 9 takes it outside the window, so gamma loses event 8.
    old_rows.append(
        {
            "event_no": 8,
            "revision": 2,
            "event_time": 9,
            "station": "alpha",
            "amount": 60,
        }
    )
    _make_partition(
        old_path, old_rows, time_index="idx_time_old", event_index="idx_event_old"
    )

    db.attach("old", old_path)
    partitions = [
        EventPartition("p1", time_index="idx_time_p1", event_index="idx_event_p1"),
        EventPartition("p2", time_index="idx_time_p2", event_index="idx_event_p2"),
        # This partition has no history in the window. Do not even probe its
        # time index: only candidate event numbers should reach it.
        EventPartition(
            "old",
            time_index="idx_time_old",
            event_index="idx_event_old",
            max_time=9,
            scan_time_index=False,
        ),
    ]

    actual = db.daily_report(
        partitions=partitions,
        start=10,
        end=20,
        revision=2,
    )
    expected = [
        {"station": "beta", "amount": 200},
        {"station": "alpha", "amount": 100},
        {"station": "delta", "amount": 0},
        {"station": "gamma", "amount": 0},
        {"station": "solo", "amount": 0},
    ]
    assert actual == expected
    assert actual == _reference_report(
        main_path, [p1_path, p2_path, old_path], 10, 20, 2
    )

    query = compile_daily_report(
        db=db,
        partitions=partitions,
        start=10,
        end=20,
        revision=2,
    )
    # The bound parameters drive the actual run.
    assert query.params["start"] == 10
    assert query.params["end"] == 20
    assert query.params["revision"] == 2
    assert query.params["candidate_event_numbers"] == "[]"
    plan = _query_plan(db, query)

    # Window discovery uses each overlapping partition's time index.
    assert any("idx_time_p1" in line for line in plan)
    assert any("idx_time_p2" in line for line in plan)
    # The old partition is reached only by event number, never by its time
    # index or a full table scan.
    old_lines = [line for line in plan if line.startswith("SEARCH p2")]
    assert old_lines, plan
    assert all(
        "idx_event_old" in line and "(event_no=? AND revision<?)" in line
        for line in old_lines
    )
    assert not any("SCAN p2" in line for line in plan)
    assert not any("idx_time_old" in line for line in plan)
    # The candidate discovery itself is an indexed range search, not a scan.
    assert not any("SCAN p0" in line or "SCAN p1" in line for line in plan)

    # Explicit candidate event numbers are also looked up by key.
    query = compile_daily_report(
        db=db,
        partitions=partitions,
        start=10,
        end=20,
        revision=2,
        candidate_event_numbers=[8],
    )
    assert json.loads(query.params["candidate_event_numbers"]) == [8]
