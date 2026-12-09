"""Datasette plugin that publishes the versioned coverage report.

Run with::

    datasette coverage_report/coverage.sqlite3 \\
      --plugins-dir coverage_report \\
      -c coverage_report/datasette.yaml

The SQLite file is rebuilt from the signed ledger by ``build.py``.  This
plugin only registers the report as a hidden internal-style database and
exposes the review queries; it never rewrites an edition in place.
"""

from __future__ import annotations

import pathlib

from datasette import hookimpl
from datasette.database import Database

DATABASE = "coverage"
DEFAULT_PATH = pathlib.Path(__file__).with_name("coverage.sqlite3")


def queries():
    return [
        {
            "name": "editions",
            "title": "Report editions",
            "description": (
                "Every signed edition with its issue date, policy, and whether "
                "it is the canonical edition."
            ),
            "sql": """
                select edition_id, label, issued_at, signed_at,
                       policy, previous_edition_id, attribution,
                       window_from, window_to, note
                from report_editions
                order by signed_at
            """,
        },
        {
            "name": "daily",
            "title": "Daily coverage by edition",
            "description": (
                "One row per edition, scenario, date and channel. Denominators "
                "and numerators are per identity, so several valid numbers for "
                "one channel count once."
            ),
            "sql": """
                select edition_id, edition_label, service_date,
                       scenario_id, scenario_label, canonical,
                       group_id, display_name, attribution,
                       denominator, numerator, status,
                       lower_num, upper_num, lower_den, upper_den, note
                from report_channels
                where (:edition is null or :edition = '' or edition_id = :edition)
                  and (:scenario is null or :scenario = '' or scenario_id = :scenario)
                  and (:from_date is null or :from_date = '' or service_date >= :from_date)
                  and (:to_date is null or :to_date = '' or service_date <= :to_date)
                order by service_date, edition_id, scenario_id, group_id
            """,
            "params": ["edition", "scenario", "from_date", "to_date"],
        },
        {
            "name": "totals",
            "title": "Daily coverage totals",
            "description": (
                "Exact denominator, numerator and percentage for each edition "
                "and scenario. Use with the bounds query to see unresolved "
                "candidates."
            ),
            "sql": """
                select t.edition_id, e.label as edition_label,
                       t.service_date, t.scenario_id,
                       s.label as scenario_label, s.canonical,
                       t.denominator, t.numerator, t.coverage_percent
                from report_totals t
                join report_editions e on e.edition_id = t.edition_id
                join edition_scenarios s
                  on s.edition_id = t.edition_id
                 and s.scenario_id = t.scenario_id
                where (:edition is null or :edition = '' or t.edition_id = :edition)
                  and (:scenario is null or :scenario = '' or t.scenario_id = :scenario)
                  and (:from_date is null or :from_date = '' or t.service_date >= :from_date)
                  and (:to_date is null or :to_date = '' or t.service_date <= :to_date)
                order by t.service_date, t.edition_id, t.scenario_id
            """,
            "params": ["edition", "scenario", "from_date", "to_date"],
        },
        {
            "name": "bounds",
            "title": "Reviewable coverage bounds",
            "description": (
                "Confirmed coverage plus unresolved candidates. Lower and upper "
                "values differ only where an unconfirmed or conflicting "
                "identity could change the result."
            ),
            "sql": """
                select b.edition_id, e.label as edition_label, b.service_date,
                       b.scenario_id, s.label as scenario_label,
                       b.confirmed_denominator, b.confirmed_numerator,
                       b.lower_num, b.upper_num, b.lower_den, b.upper_den
                from report_bounds b
                join report_editions e on e.edition_id = b.edition_id
                join edition_scenarios s
                  on s.edition_id = b.edition_id and s.scenario_id = b.scenario_id
                where (:edition is null or :edition = '' or b.edition_id = :edition)
                  and (:scenario is null or :scenario = '' or b.scenario_id = :scenario)
                  and (:from_date is null or :from_date = '' or b.service_date >= :from_date)
                  and (:to_date is null or :to_date = '' or b.service_date <= :to_date)
                order by b.service_date, b.edition_id, b.scenario_id
            """,
            "params": ["edition", "scenario", "from_date", "to_date"],
        },
        {
            "name": "review_queue",
            "title": "Pending review queue",
            "description": (
                "Unconfirmed identities and scenario conflicts, with the exact "
                "number range each candidate could add or move."
            ),
            "sql": """
                select edition_id, edition_label, service_date, scenario_id,
                       group_id, display_name, numbers, reason,
                       lower_num, upper_num, lower_den, upper_den, note
                from report_review_queue
                where (:edition is null or :edition = '' or edition_id = :edition)
                  and (:from_date is null or :from_date = '' or service_date >= :from_date)
                  and (:to_date is null or :to_date = '' or service_date <= :to_date)
                order by service_date, edition_id, scenario_id, group_id
            """,
            "params": ["edition", "from_date", "to_date"],
        },
        {
            "name": "confirmation_timeline",
            "title": "Confirmation timeline",
            "description": (
                "When each identity was confirmed, when the confirmation "
                "became effective, and whether that confirmation was signed "
                "by a given edition's issue date."
            ),
            "sql": """
                select edition_id, edition_label, edition_signed_at,
                       identity_id, display_name, attribution_number,
                       edition_state, confirmation_id, confirmation_state,
                       signed_date, effective_from, effective_to,
                       signature_basis, window_basis, note
                from report_confirmation_timeline
                where (:edition is null or :edition = '' or edition_id = :edition)
                  and (:identity is null or :identity = '' or identity_id = :identity)
                order by identity_id, effective_from, edition_id
            """,
            "params": ["edition", "identity"],
        },
        {
            "name": "ticket_timeline",
            "title": "Migration ticket timeline",
            "description": (
                "When each ticket was signed and when it took effect. An "
                "edition can only use tickets signed by its issue date, so "
                "later tickets never alter an older edition."
            ),
            "sql": """
                select edition_id, edition_label, edition_signed_at,
                       scenario_id, scenario_label, canonical,
                       ticket_id, from_number, to_number, state,
                       signed_date, effective_date, signature_basis,
                       applied, note
                from report_ticket_timeline
                where (:edition is null or :edition = '' or edition_id = :edition)
                  and (:scenario is null or :scenario = '' or scenario_id = :scenario)
                order by signed_date, effective_date, edition_id
            """,
            "params": ["edition", "scenario"],
        },
        {
            "name": "number_history",
            "title": "Number history for a channel",
            "description": (
                "Every legacy, temporary and current number reached by a ticket, "
                "with the date the ticket was signed and the date it applied."
            ),
            "sql": """
                select identity_id, display_name, number, kind,
                       valid_from, valid_to, reached_by_ticket
                from report_identity_numbers
                where (:identity is null or :identity = '' or identity_id = :identity)
                order by identity_id, valid_from
            """,
            "params": ["identity"],
        },
        {
            "name": "scenario_changes",
            "title": "Exact scenario differences",
            "description": (
                "Both candidate outcomes for conflicting tickets, measured "
                "against the canonical scenario for the same edition and date."
            ),
            "sql": """
                select edition_id, service_date, scenario_id, scenario_label,
                       group_id, display_name, canonical_attribution,
                       scenario_attribution, canonical_denominator,
                       canonical_numerator, scenario_denominator,
                       scenario_numerator, denominator_delta, numerator_delta
                from report_scenario_changes
                where (:edition is null or :edition = '' or edition_id = :edition)
                order by service_date, scenario_id, group_id
            """,
            "params": ["edition"],
        },
        {
            "name": "scenario_total_changes",
            "title": "Scenario total changes",
            "description": (
                "Day-level totals for each non-canonical scenario compared "
                "with the retained signed version."
            ),
            "sql": """
                select edition_id, service_date, scenario_id, scenario_label,
                       scenario_denominator, scenario_numerator,
                       canonical_denominator, canonical_numerator,
                       denominator_delta, numerator_delta
                from report_edition_scenario_changes
                where (:edition is null or :edition = '' or edition_id = :edition)
                order by service_date, scenario_id
            """,
            "params": ["edition"],
        },
        {
            "name": "edition_impact",
            "title": "Late-ticket impact by edition",
            "description": (
                "Exactly which dates and channels a later edition changed, "
                "with before and after values. Rows absent here are unchanged."
            ),
            "sql": """
                select edition_id, edition_label, scenario_id,
                       scenario_label, service_date, group_id,
                       display_name, previous_attribution,
                       previous_denominator, previous_numerator,
                       scenario_attribution, scenario_denominator,
                       scenario_numerator, denominator_delta,
                       numerator_delta
                from report_edition_scope
                where (:edition is null or :edition = '' or edition_id = :edition)
                  and (:from_date is null or :from_date = '' or service_date >= :from_date)
                  and (:to_date is null or :to_date = '' or service_date <= :to_date)
                order by service_date, scenario_id, group_id
            """,
            "params": ["edition", "from_date", "to_date"],
        },
        {
            "name": "edition_summary",
            "title": "Edition totals and movement",
            "description": (
                "Total denominator and numerator per edition and scenario, plus "
                "how many rows moved from the previous edition."
            ),
            "sql": """
                select t.edition_id, t.label, t.signed_at, t.scenario_id,
                       t.scenario_label, t.canonical, t.service_days,
                       t.denominator_total, t.numerator_total,
                       i.changed_rows, i.numerator_movement,
                       i.denominator_movement,
                       i.first_changed_date, i.last_changed_date
                from report_edition_totals t
                left join report_edition_impact i
                  on i.edition_id = t.edition_id
                where (:edition is null or :edition = '' or t.edition_id = :edition)
                order by t.signed_at, t.scenario_id
            """,
            "params": ["edition"],
        },
    ]


async def install(datasette, path=None):
    path = path or (
        datasette.config.get("coverage_report_path")
        if datasette.config
        else None
    )
    path = path or str(DEFAULT_PATH)
    if DATABASE not in datasette.databases:
        datasette.add_database(
            Database(datasette, path=path), name=DATABASE, route=DATABASE
        )
    for query in queries():
        await datasette.add_query(
            DATABASE,
            query["name"],
            query["sql"],
            title=query["title"],
            description=query["description"],
            parameters=query.get("params", []),
            hide_sql=False,
            is_trusted=True,
            source="coverage-report",
        )


@hookimpl
async def startup(datasette):
    await install(datasette)
