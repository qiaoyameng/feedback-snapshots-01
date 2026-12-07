"""
Row-level lineage regression for the quantity view.

The application query UNION ALLs two source tables:

* ``quantity_direct`` supplies ``quantity`` directly;
* ``quantity_converted`` supplies ``raw_quantity`` which the registered
  ``convert_quantity`` function turns into the canonical quantity.

The outer query filters on the date column, applies ``DISTINCT`` on
``(site, quantity)`` and then orders and paginates.

These tests pin the required behaviour end to end with real SQL, bound
parameters and the real registered conversion result:

* page 1 has exactly one ``("ST-01", 6)`` row, contributed by the first two
  source rows (one per branch);
* the third ``("ST-01", 6)`` source row is removed by the date filter and
  joins the lineage once the window is widened;
* the fourth row ``("ST-02", 5)`` is outside the first page and appears on
  the next page;
* lineage is observed from SQL probe results (source identity + branch +
  raw/converted values + filter-only columns), never from hand-filled expected
  sources, from an id-augmented DISTINCT, or from function call counts.
"""

import json
from types import SimpleNamespace

import pytest

from sqlite_utils import Database
from sqlite_utils.lineage import (
    LineageBranch,
    LineageRecorder,
    LineageView,
    record_lineage,
)


CONVERT_FUNCTION = "convert_quantity"

DIRECT_TABLE = "quantity_direct"
CONVERTED_TABLE = "quantity_converted"
SITE_PRIMARY = "ST-01"
SITE_OTHER = "ST-02"

WINDOW = {"date_from": "2026-12-01", "date_to": "2026-12-07"}
WIDE_WINDOW = {"date_from": "2026-12-01", "date_to": "2026-12-31"}
PAGE_ONE = {**WINDOW, "limit": 1, "offset": 0}
PAGE_TWO = {**WINDOW, "limit": 1, "offset": 1}
FULL_PAGE = {**WINDOW, "limit": 10, "offset": 0}
WIDE_PAGE_ONE = {**WIDE_WINDOW, "limit": 1, "offset": 0}

# The application's existing sqlite-utils query. It exposes only the two
# output columns - provenance is never added to this statement.
QUANTITY_VIEW_SQL = """
SELECT DISTINCT site, quantity
FROM (
    SELECT site, quantity, observed_on
    FROM quantity_direct
    UNION ALL
    SELECT site, convert_quantity(raw_quantity) AS quantity, observed_on
    FROM quantity_converted
) AS sources
WHERE observed_on BETWEEN :date_from AND :date_to
ORDER BY quantity DESC, site ASC
LIMIT :limit OFFSET :offset
""".strip()

LINEAGE_VIEW = LineageView(
    name="quantity_view",
    branches=(
        LineageBranch(
            label="direct",
            table=DIRECT_TABLE,
            quantity_expr="quantity",
            raw_expr="quantity",
            identity_column="id",
            filter_columns=("observed_on",),
        ),
        LineageBranch(
            label="converted",
            table=CONVERTED_TABLE,
            quantity_expr=f"{CONVERT_FUNCTION}(raw_quantity)",
            raw_expr="raw_quantity",
            identity_column="id",
            filter_columns=("observed_on",),
        ),
    ),
    filter_sql="observed_on BETWEEN :date_from AND :date_to",
    order_sql="quantity DESC, site ASC",
)


def convert_quantity(raw):
    # Legacy source stores tenths of the canonical quantity: 60 -> 6.
    return int(raw) // 10


def build_quantity_database(db: Database, call_log: list | None = None) -> list:
    calls = call_log if call_log is not None else []

    def recording_convert(raw):
        result = convert_quantity(raw)
        calls.append((raw, result))
        return result

    db.register_function(
        recording_convert,
        name=CONVERT_FUNCTION,
        deterministic=True,
        replace=True,
    )

    db.execute(
        """
        CREATE TABLE quantity_direct (
            id INTEGER PRIMARY KEY,
            site TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            observed_on TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE quantity_converted (
            id INTEGER PRIMARY KEY,
            site TEXT NOT NULL,
            raw_quantity INTEGER NOT NULL,
            observed_on TEXT NOT NULL
        )
        """
    )

    # Row 1: same site/quantity as row 2, delivered straight through.
    db.execute(
        "INSERT INTO quantity_direct (id, site, quantity, observed_on) "
        "VALUES (?, ?, ?, ?)",
        (1, SITE_PRIMARY, 6, "2026-12-02"),
    )
    # Row 2: same site/quantity, reached through the registered conversion
    # function (raw 60 tenths -> 6).
    db.execute(
        "INSERT INTO quantity_converted (id, site, raw_quantity, observed_on) "
        "VALUES (?, ?, ?, ?)",
        (1, SITE_PRIMARY, 60, "2026-12-03"),
    )
    # Row 3: same site and also yields 6, but dated outside the first window.
    db.execute(
        "INSERT INTO quantity_direct (id, site, quantity, observed_on) "
        "VALUES (?, ?, ?, ?)",
        (2, SITE_PRIMARY, 6, "2026-12-20"),
    )
    # Row 4: a different site with quantity 5, ordered after the 6 row.
    db.execute(
        "INSERT INTO quantity_direct (id, site, quantity, observed_on) "
        "VALUES (?, ?, ?, ?)",
        (3, SITE_OTHER, 5, "2026-12-04"),
    )
    return calls


@pytest.fixture
def quantity_db(fresh_db):
    calls: list = []
    build_quantity_database(fresh_db, calls)
    return SimpleNamespace(db=fresh_db, calls=calls)


def contribution_refs(lineage):
    return [
        (contribution.source_table, contribution.source_row, contribution.branch)
        for contribution in lineage.contributions
    ]


def test_registered_conversion_is_verified_with_bound_values(quantity_db):
    db = quantity_db.db
    stored_raw = db.execute(
        "SELECT raw_quantity FROM quantity_converted WHERE id = ?", (1,)
    ).fetchone()[0]
    assert stored_raw == 60
    converted = db.execute(
        f"SELECT {CONVERT_FUNCTION}(?)", (stored_raw,)
    ).fetchone()[0]
    assert converted == 6
    assert quantity_db.calls == [(60, 6)]


def test_page_one_has_one_distinct_six_row_from_first_two_sources(quantity_db):
    db = quantity_db.db

    # The real application call through sqlite-utils query: two columns only.
    rows = list(db.query(QUANTITY_VIEW_SQL, PAGE_ONE))
    assert rows == [{"site": SITE_PRIMARY, "quantity": 6}]
    assert list(rows[0].keys()) == ["site", "quantity"]

    # The reusable recorder runs that same real call (same SQL string, same
    # bound values) and observes lineage from its probe.
    report = LineageRecorder(db, LINEAGE_VIEW).observe(
        PAGE_ONE, sql=QUANTITY_VIEW_SQL
    )
    assert report.sql == QUANTITY_VIEW_SQL
    assert report.rows == rows

    lineage = report.lineage_for(site=SITE_PRIMARY, quantity=6)
    assert lineage.row == {"site": SITE_PRIMARY, "quantity": 6}
    assert "observed_on" not in lineage.row

    assert contribution_refs(lineage) == [
        (DIRECT_TABLE, 1, "direct"),
        (CONVERTED_TABLE, 1, "converted"),
    ]

    by_branch = {contribution.branch: contribution for contribution in lineage.contributions}

    direct = by_branch["direct"]
    assert direct.raw_value == 6
    assert direct.quantity == 6
    assert direct.filter_values == {"observed_on": "2026-12-02"}

    converted = by_branch["converted"]
    assert converted.raw_value == 60
    # The converted quantity is the actual SQL evaluation of the registered
    # function over the stored bound value, not a value supplied by the test.
    assert converted.quantity == 6
    assert converted.filter_values == {"observed_on": "2026-12-03"}

    # The conversion really ran on the converted branch during the calls.
    assert (60, 6) in quantity_db.calls


def test_third_same_value_row_joins_lineage_when_date_window_expands(quantity_db):
    db = quantity_db.db

    narrow_report = record_lineage(db, LINEAGE_VIEW, PAGE_ONE)
    assert contribution_refs(narrow_report.lineage_for(site=SITE_PRIMARY, quantity=6)) == [
        (DIRECT_TABLE, 1, "direct"),
        (CONVERTED_TABLE, 1, "converted"),
    ]

    # Widening the bound date window lets row 3 (2026-12-20) through.
    wide_rows = list(db.query(QUANTITY_VIEW_SQL, WIDE_PAGE_ONE))
    assert wide_rows == [{"site": SITE_PRIMARY, "quantity": 6}]

    wide_report = record_lineage(db, LINEAGE_VIEW, WIDE_PAGE_ONE)
    lineage = wide_report.lineage_for(site=SITE_PRIMARY, quantity=6)
    assert contribution_refs(lineage) == [
        (DIRECT_TABLE, 1, "direct"),
        (DIRECT_TABLE, 2, "direct"),
        (CONVERTED_TABLE, 1, "converted"),
    ]

    third = next(
        contribution
        for contribution in lineage.contributions
        if contribution.source_table == DIRECT_TABLE and contribution.source_row == 2
    )
    assert third.quantity == 6
    assert third.filter_values == {"observed_on": "2026-12-20"}

    # The narrow probe itself never sees row 3: the date predicate is real SQL.
    narrow_probe = list(db.query(LINEAGE_VIEW.probe_sql(), WINDOW))
    narrow_six = next(
        row for row in narrow_probe if row["site"] == SITE_PRIMARY and row["quantity"] == 6
    )
    narrow_contributions = json.loads(narrow_six["contributions"])
    assert {item["source_row"] for item in narrow_contributions} == {1}


def test_next_page_independently_returns_other_site_five(quantity_db):
    db = quantity_db.db

    page_one = list(db.query(QUANTITY_VIEW_SQL, PAGE_ONE))
    page_two = list(db.query(QUANTITY_VIEW_SQL, PAGE_TWO))
    assert page_one == [{"site": SITE_PRIMARY, "quantity": 6}]
    assert page_two == [{"site": SITE_OTHER, "quantity": 5}]
    assert list(page_two[0].keys()) == ["site", "quantity"]

    page_two_report = LineageRecorder(db, LINEAGE_VIEW).observe(
        PAGE_TWO, sql=QUANTITY_VIEW_SQL
    )
    lineage_five = page_two_report.lineage_for(site=SITE_OTHER, quantity=5)
    assert contribution_refs(lineage_five) == [(DIRECT_TABLE, 3, "direct")]
    assert lineage_five.contributions[0].raw_value == 5
    assert lineage_five.contributions[0].quantity == 5
    assert lineage_five.contributions[0].filter_values == {"observed_on": "2026-12-04"}

    # The 5 row is not part of page 1's observed rows or lineage.
    page_one_report = LineageRecorder(db, LINEAGE_VIEW).observe(PAGE_ONE)
    assert [row["site"] for row in page_one_report.rows] == [SITE_PRIMARY]
    with pytest.raises(KeyError):
        page_one_report.lineage_for(site=SITE_OTHER, quantity=5)


def test_full_page_accounts_for_every_in_window_source_row_once(quantity_db):
    db = quantity_db.db
    report = record_lineage(db, LINEAGE_VIEW, FULL_PAGE)

    assert report.rows == [
        {"site": SITE_PRIMARY, "quantity": 6},
        {"site": SITE_OTHER, "quantity": 5},
    ]
    lineage_by_key = {lineage.key: lineage for lineage in report.lineages}
    assert set(lineage_by_key) == {(SITE_PRIMARY, 6), (SITE_OTHER, 5)}

    all_refs = [
        ref
        for lineage in report.lineages
        for ref in contribution_refs(lineage)
    ]
    # In-window source rows are direct #1, converted #1 and direct #3;
    # direct #2 (2026-12-20) stays outside the window.
    assert sorted(all_refs) == sorted(
        [
            (DIRECT_TABLE, 1, "direct"),
            (CONVERTED_TABLE, 1, "converted"),
            (DIRECT_TABLE, 3, "direct"),
        ]
    )


def test_lineage_probe_keeps_distinct_cardinality_unlike_id_augmented_distinct(quantity_db):
    db = quantity_db.db
    params = FULL_PAGE

    plain_rows = list(db.query(QUANTITY_VIEW_SQL, params))
    assert len(plain_rows) == 2

    # The forbidden shortcut: append source identity to the DISTINCT projection.
    # It turns the single ST-01/6 output row into two rows (one per source).
    id_augmented_sql = """
        SELECT DISTINCT site, quantity, source_table, source_row
        FROM (
            SELECT site, quantity, 'quantity_direct' AS source_table,
                   id AS source_row, observed_on
            FROM quantity_direct
            UNION ALL
            SELECT site, convert_quantity(raw_quantity), 'quantity_converted',
                   id AS source_row, observed_on
            FROM quantity_converted
        ) AS sources
        WHERE observed_on BETWEEN :date_from AND :date_to
        ORDER BY quantity DESC, site ASC, source_table, source_row
        LIMIT :limit OFFSET :offset
    """.strip()
    augmented_rows = list(db.query(id_augmented_sql, params))
    assert len(augmented_rows) == 3
    assert {
        (row["site"], row["quantity"]) for row in augmented_rows
    } == {(SITE_PRIMARY, 6), (SITE_OTHER, 5)}

    # The recorder's probe groups by the DISTINCT keys and aggregates source
    # identities, so its group count matches the original DISTINCT result.
    probe_rows = list(db.query(LINEAGE_VIEW.probe_sql(), WINDOW))
    assert len(probe_rows) == len(plain_rows) == 2
    assert {
        (row["site"], row["quantity"]) for row in probe_rows
    } == {(SITE_PRIMARY, 6), (SITE_OTHER, 5)}

    report = LineageRecorder(db, LINEAGE_VIEW).observe(params)
    assert len(report.lineages) == len(plain_rows)
    six = report.lineage_for(site=SITE_PRIMARY, quantity=6)
    assert len(six.contributions) == 2


def test_lineage_is_observed_from_live_rows_not_preset_sources(quantity_db):
    db = quantity_db.db
    recorder = LineageRecorder(db, LINEAGE_VIEW)

    first_report = recorder.observe(PAGE_ONE)
    assert len(first_report.contributions_for(site=SITE_PRIMARY, quantity=6)) == 2

    # Add a new converted source row with the same site and converted value,
    # using the row id SQLite actually assigns via the bound insert.
    cursor = db.execute(
        "INSERT INTO quantity_converted (site, raw_quantity, observed_on) "
        "VALUES (?, ?, ?)",
        (SITE_PRIMARY, 60, "2026-12-05"),
    )
    new_row_id = cursor.lastrowid
    assert new_row_id is not None

    second_report = recorder.observe(PAGE_ONE)
    lineage = second_report.lineage_for(site=SITE_PRIMARY, quantity=6)
    assert contribution_refs(lineage) == [
        (DIRECT_TABLE, 1, "direct"),
        (CONVERTED_TABLE, 1, "converted"),
        (CONVERTED_TABLE, new_row_id, "converted"),
    ]
    new_contribution = next(
        contribution
        for contribution in lineage.contributions
        if contribution.source_table == CONVERTED_TABLE
        and contribution.source_row == new_row_id
    )
    assert new_contribution.raw_value == 60
    assert new_contribution.quantity == 6
    assert new_contribution.filter_values == {"observed_on": "2026-12-05"}

    # Function-call records are value-only: both converted rows invoke the
    # function with the same (60, 6) arguments/result, so call counts cannot
    # name the contributing rows. The SQL probe separates them by source id.
    assert quantity_db.calls
    assert set(quantity_db.calls) == {(60, 6)}
    converted_refs = [
        contribution.source_row
        for contribution in lineage.contributions
        if contribution.branch == "converted"
    ]
    assert converted_refs == [1, new_row_id]


def test_report_is_json_serializable_and_reusable_across_pages(quantity_db):
    db = quantity_db.db
    recorder = LineageRecorder(db, LINEAGE_VIEW)

    page_one = recorder.observe(PAGE_ONE, sql=QUANTITY_VIEW_SQL)
    payload = page_one.to_dict()
    decoded = json.loads(json.dumps(payload))

    assert decoded["view"] == "quantity_view"
    assert decoded["rows"] == [{"site": SITE_PRIMARY, "quantity": 6}]
    assert decoded["params"]["limit"] == 1
    six_lineage = decoded["lineage"][0]
    assert six_lineage["row"] == {"site": SITE_PRIMARY, "quantity": 6}
    assert [item["source_table"] for item in six_lineage["contributions"]] == [
        DIRECT_TABLE,
        CONVERTED_TABLE,
    ]
    assert six_lineage["contributions"][1]["filter_values"] == {
        "observed_on": "2026-12-03"
    }

    # The same recorder/plan is reused for the next page with new bound values.
    page_two = recorder.observe(PAGE_TWO)
    assert page_two.rows == [{"site": SITE_OTHER, "quantity": 5}]
    five_contributions = page_two.contributions_for(site=SITE_OTHER, quantity=5)
    assert contribution_refs(page_two.lineage_for(site=SITE_OTHER, quantity=5)) == [
        (DIRECT_TABLE, 3, "direct")
    ]
    assert five_contributions[0].filter_values == {"observed_on": "2026-12-04"}

    # The functional wrapper returns the same observation contract.
    wrapped = record_lineage(db, LINEAGE_VIEW, PAGE_ONE, sql=QUANTITY_VIEW_SQL)
    assert wrapped.rows == page_one.rows
    assert contribution_refs(wrapped.lineage_for(site=SITE_PRIMARY, quantity=6)) == [
        (DIRECT_TABLE, 1, "direct"),
        (CONVERTED_TABLE, 1, "converted"),
    ]
