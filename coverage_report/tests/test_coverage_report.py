import json
import pathlib

import pytest
from datasette.app import Datasette

from coverage_report import build, datasette_plugin

ROOT = pathlib.Path(__file__).parent.parent
SAMPLE = ROOT / "sample.json"


@pytest.fixture(scope="module")
def report_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("coverage") / "coverage.sqlite3"
    build.build_database(path, json.loads(SAMPLE.read_text()))
    return path


@pytest.fixture(scope="module")
def report(report_path):
    import sqlite3

    conn = sqlite3.connect(report_path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def row(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def rows(conn, sql, params=()):
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def test_every_valid_number_for_one_channel_counts_once(report):
    # L and P both have approved accounts on 2026-11-16 and 2026-11-20.
    current = row(
        report,
        "select denominator, numerator from report_daily "
        "where edition_id='ed-current' and scenario_id='base' "
        "and service_date='2026-11-16' and group_id='chan-L'",
    )
    assert (current["denominator"], current["numerator"]) == (1, 1)


def test_multiple_accounts_on_one_number_count_once(report):
    # Two approved N accounts on 2026-11-10 and 2026-11-20.
    account_count = row(
        report,
        "select count(*) from service_accounts where number in ('L','N','P','Q') "
        "and service_date='2026-11-16' and review_status='approved'",
    )[0]
    assert account_count >= 2
    daily = row(
        report,
        "select numerator from report_daily where edition_id='ed-current' "
        "and scenario_id='base' and service_date='2026-11-16' "
        "and group_id in ('chan-L','chan-Q')",
    )
    assert daily["numerator"] == 1


def test_legacy_edition_uses_l_as_its_own_attribution(report):
    legacy = row(
        report,
        "select attribution, denominator, numerator from report_daily "
        "where edition_id='ed-legacy' and service_date='2026-11-09' "
        "and group_id='chan-L'",
    )
    assert dict(legacy) == {
        "attribution": "L",
        "denominator": 1,
        "numerator": 1,
    }
    current = row(
        report,
        "select attribution from report_daily where edition_id='ed-current' "
        "and scenario_id='base' and service_date='2026-11-09' "
        "and group_id='chan-L'",
    )
    assert current["attribution"] == "L"


def test_current_edition_moves_through_n_to_p_by_date(report):
    dates = {
        "2026-11-09": "L",
        "2026-11-10": "N",
        "2026-11-15": "N",
        "2026-11-16": "P",
        "2026-11-20": "P",
    }
    for day, expected in dates.items():
        actual = row(
            report,
            "select attribution from report_daily where edition_id='ed-current' "
            "and scenario_id='base' and service_date=? and group_id='chan-L'",
            [day],
        )
        assert actual["attribution"] == expected


def test_q_is_independent_despite_display_name_equal_to_p(report):
    q_rows = rows(
        report,
        "select * from report_channels where group_id='chan-Q' "
        "and edition_id='ed-current' "
        "and service_date='2026-11-16' and scenario_id='base'",
    )
    assert len(q_rows) == 1
    assert q_rows[0]["display_name"] == "P"
    assert q_rows[0]["attribution"] == "Q"
    # Q keeps its own denominator even when L's P has valid accounts.
    assert q_rows[0]["denominator"] == 1


def test_original_and_current_editions_are_reopenable(report):
    ids = {item["edition_id"] for item in rows(report, "select * from report_editions")}
    assert ids == {"ed-legacy", "ed-original", "ed-current"}
    original = row(
        report,
        "select signed_at, previous_edition_id from report_editions "
        "where edition_id='ed-original'",
    )
    assert dict(original) == {
        "signed_at": "2026-11-24",
        "previous_edition_id": "ed-legacy",
    }


def test_confirmation_and_ticket_dates_are_drillable(report):
    confirmations = rows(
        report,
        "select identity_id, signed_date, effective_from, signature_basis "
        "from report_confirmation_timeline where edition_id='ed-original' "
        "and identity_id='chan-L'",
    )
    assert confirmations and confirmations[0]["signed_date"] == "2026-11-02"

    tickets = rows(
        report,
        "select ticket_id, signed_date, effective_date, signature_basis, "
        "applied from report_ticket_timeline where edition_id='ed-original'",
    )
    by_id = {ticket["ticket_id"]: ticket for ticket in tickets}
    assert by_id["m1"]["signed_date"] == "2026-11-10"
    assert by_id["m1"]["effective_date"] == "2026-11-10"
    assert by_id["m2"]["signature_basis"] == "signed_by_issue"
    assert by_id["m4"]["signature_basis"] == "not_signed_by_issue"
    assert by_id["m4"]["applied"] == 0



def test_late_ticket_only_affects_current_channel_and_date(report):
    # The canonical edition retains the original signed version, so the
    # current edition must match the original for every overlapping date.
    mismatches = report.execute(
        """
        select d1.service_date, d1.group_id
        from report_daily d1
        join report_daily d2
          on d1.service_date = d2.service_date
         and d1.group_id = d2.group_id
        where d1.edition_id = 'ed-original' and d1.scenario_id = 'base'
          and d2.edition_id = 'ed-current' and d2.scenario_id = 'base'
          and d1.service_date <= '2026-11-24'
          and (
              d1.denominator != d2.denominator
              or d1.numerator != d2.numerator
              or d1.attribution != d2.attribution
          )
        """
    ).fetchall()
    assert mismatches == []

    # The later ticket changes only Q, and only on 11-16 and 11-20.
    scenario_changes = rows(
        report,
        "select service_date, group_id, denominator_delta, numerator_delta "
        "from report_scenario_changes where edition_id='ed-current' "
        "order by service_date, group_id",
    )
    assert {(item["service_date"], item["group_id"], item["denominator_delta"],
            item["numerator_delta"]) for item in scenario_changes} == {
        ("2026-11-16", "chan-Q", 0, 1),
        ("2026-11-20", "chan-Q", 0, 1),
    }

    # Day totals in the canonical edition are identical for both editions.
    canonical_totals = rows(
        report,
        "select service_date, denominator, numerator from report_totals "
        "where edition_id='ed-current' and scenario_id='base' "
        "and service_date <= '2026-11-24' order by service_date",
    )
    original_totals = rows(
        report,
        "select service_date, denominator, numerator from report_totals "
        "where edition_id='ed-original' and scenario_id='base' "
        "and service_date <= '2026-11-24' order by service_date",
    )
    assert canonical_totals == original_totals


def test_conflicting_tickets_expose_two_reviewable_outcomes(report):
    base = row(
        report,
        "select numerator, denominator from report_daily "
        "where edition_id='ed-current' and service_date='2026-11-16' "
        "and scenario_id='base' and group_id='chan-Q'",
    )
    supplemental = row(
        report,
        "select numerator, denominator from report_daily "
        "where edition_id='ed-current' and service_date='2026-11-16' "
        "and scenario_id='supplemental' and group_id='chan-Q'",
    )
    assert (base["numerator"], base["denominator"]) == (0, 1)
    assert (supplemental["numerator"], supplemental["denominator"]) == (1, 1)

    conflict = row(
        report, "select * from report_conflict where service_date='2026-11-16'"
    )
    assert conflict["lower_num"] == 0
    assert conflict["upper_num"] == 1


def test_pending_candidate_has_bounds_and_preserves_other_totals(report):
    bounds = row(
        report,
        "select * from report_bounds where edition_id='ed-current' "
        "and service_date='2026-11-20' and scenario_id='base'",
    )
    assert bounds["confirmed_numerator"] == 1
    assert bounds["confirmed_denominator"] == 5
    assert (bounds["lower_num"], bounds["upper_num"]) == (1, 2)
    assert (bounds["lower_den"], bounds["upper_den"]) == (5, 6)

    queue = rows(
        report,
        "select * from report_review_queue where edition_id='ed-current' "
        "and service_date='2026-11-20' and scenario_id='base' "
        "and reason='unconfirmed_identity'",
    )
    assert len(queue) == 1
    assert json.loads(queue[0]["numbers"]) == ["XK"]


def test_edition_daily_totals_stay_consistent(report):
    for item in rows(
        report,
        "select edition_id, service_date, denominator, numerator "
        "from report_totals where edition_id='ed-current' and scenario_id='base'",
    ):
        grouped = row(
            report,
            "select sum(denominator), sum(numerator) from report_daily "
            "where edition_id='ed-current' and scenario_id='base' "
            "and service_date=?",
            [item["service_date"]],
        )
        assert (grouped[0], grouped[1]) == (
            item["denominator"],
            item["numerator"],
        )



def test_rejected_account_does_not_cover(report):
    # S1 has a rejected account on 2026-11-20 and is uncovered that day.
    daily = row(
        report,
        "select numerator, status from report_daily where "
        "edition_id='ed-current' and scenario_id='base' "
        "and service_date='2026-11-20' and group_id='chan-S'",
    )
    assert (daily["numerator"], daily["status"]) == (0, "uncovered")

    rejected = row(
        report,
        "select count(*) from service_accounts where service_date='2026-11-20' "
        "and review_status='rejected'",
    )
    assert rejected[0] >= 1


def test_current_scope_is_two_cells_only(report):
    scope = rows(report, "select * from report_edition_scope")
    assert {
        (item["edition_id"], item["scenario_id"], item["service_date"],
         item["group_id"], item["denominator_delta"], item["numerator_delta"])
        for item in scope
    } == {
        ("ed-current", "supplemental", "2026-11-16", "chan-Q", 0, 1),
        ("ed-current", "supplemental", "2026-11-20", "chan-Q", 0, 1),
    }


@pytest.mark.parametrize(
    "query",
    [
        "totals",
        "bounds",
        "review_queue",
        "confirmation_timeline",
        "ticket_timeline",
        "number_history",
        "scenario_changes",
        "edition_impact",
        "edition_summary",
    ],
)
async def test_stored_queries_are_registered(report_path, query):
    ds = Datasette(memory=True)
    await ds.invoke_startup()
    await datasette_plugin.install(ds, path=str(report_path))
    response = await ds.client.get(f"/coverage/{query}.json?_shape=array")
    assert response.status_code == 200
    assert response.json() is not None
    ds.close()


async def test_current_edition_totals_differ_in_only_one_cell(report_path):
    ds = Datasette(memory=True)
    await ds.invoke_startup()
    await datasette_plugin.install(ds, path=str(report_path))
    response = await ds.client.get(
        "/coverage/scenario_total_changes.json?_shape=array"
    )
    assert response.status_code == 200
    changes = response.json()
    changed_cells = {
        (item["service_date"], item["denominator_delta"], item["numerator_delta"])
        for item in changes
    }
    assert changed_cells == {(d, 0, 1) for d in ("2026-11-16", "2026-11-20")}
    ds.close()
