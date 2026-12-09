"""Build a versioned coverage daily report for Datasette.

Raw tables are the signed ledger. Every edition and scenario is materialised
from that ledger; confirmations and tickets only apply when signed by the
edition's issue date.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

SCHEMA_PATH = pathlib.Path(__file__).with_name("schema.sql")


def _day(value: str | None) -> datetime.date | None:
    if value is None:
        return None
    return datetime.date.fromisoformat(value[:10])


def _in_interval(day: datetime.date, start: str, end: str | None) -> bool:
    return _day(start) <= day <= (_day(end) if end else datetime.date.max)


def _signed_by(signed_at: str | None, edition: "Edition") -> bool:
    return signed_at is not None and _day(signed_at) <= _day(edition.signed_at)


def _days(start: str, end: str) -> list[str]:
    first, last = _day(start), _day(end)
    result = []
    while first <= last:
        result.append(first.isoformat())
        first += datetime.timedelta(days=1)
    return result


def _number_for_identity(
    identity_id: str,
    day: datetime.date,
    numbers: list["Number"],
    policy: str,
) -> "Number | None":
    candidates = [
        number
        for number in numbers
        if number.identity_id == identity_id
        and _in_interval(day, number.valid_from, number.valid_to)
    ]
    if not candidates:
        return None
    if policy == "legacy":
        preferred = [n for n in candidates if n.kind == "legacy"] or candidates
        return sorted(preferred, key=lambda n: (n.valid_from, n.number))[0]
    reissued = [
        n for n in candidates if n.kind == "current"
    ] or [n for n in candidates if n.kind == "temporary"] or candidates
    return sorted(reissued, key=lambda n: (n.valid_from, n.number))[-1]


def _ticket_chain(
    number: str,
    day: datetime.date,
    tickets: dict[str, "Ticket"],
    numbers: dict[str, "Number"],
) -> tuple[str, list[str]]:
    chain: list[str] = []
    current = number
    seen = set()
    while current not in seen:
        seen.add(current)
        ticket = tickets.get(current)
        if ticket is None or _day(ticket.effective_at) > day:
            break
        chain.append(ticket.ticket_id)
        current = ticket.to_number
    return current, chain


@dataclass(frozen=True)
class Identity:
    identity_id: str
    display_name: str
    kind: str


@dataclass(frozen=True)
class Number:
    number: str
    identity_id: str
    kind: str
    valid_from: str
    valid_to: str | None


@dataclass(frozen=True)
class Confirmation:
    confirmation_id: str
    identity_id: str
    state: str
    signed_at: str | None
    effective_from: str
    effective_to: str | None
    note: str


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    from_number: str
    to_number: str
    signed_at: str
    effective_at: str
    state: str
    note: str


@dataclass(frozen=True)
class Account:
    account_id: str
    number: str
    service_date: str
    review_status: str
    reviewed_at: str


@dataclass(frozen=True)
class Edition:
    edition_id: str
    label: str
    issued_at: str
    signed_at: str
    previous_edition_id: str | None
    policy: str
    attribution: str
    window_from: str
    window_to: str
    note: str


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text())


def _insert_many(conn: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    columns = list(rows[0])
    conn.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES "
        f"({', '.join('?' for _ in columns)})",
        [[row[column] for column in columns] for row in rows],
    )


def load_dataset(conn: sqlite3.Connection, dataset: dict[str, Any]) -> None:
    _insert_many(
        conn,
        "identities",
        [
            {
                "identity_id": row["identity_id"],
                "display_name": row["display_name"],
                "kind": row["kind"],
            }
            for row in dataset["identities"]
        ],
    )
    _insert_many(
        conn,
        "numbers",
        [
            {
                "number": row["number"],
                "identity_id": row["identity_id"],
                "kind": row["kind"],
                "valid_from": row["valid_from"],
                "valid_to": row.get("valid_to"),
            }
            for row in dataset["numbers"]
        ],
    )
    _insert_many(
        conn,
        "identity_confirmations",
        [
            {
                "confirmation_id": row["confirmation_id"],
                "identity_id": row["identity_id"],
                "state": row["state"],
                "signed_at": row.get("signed_at"),
                "effective_from": row["effective_from"],
                "effective_to": row.get("effective_to"),
                "note": row.get("note", ""),
            }
            for row in dataset["confirmations"]
        ],
    )
    _insert_many(
        conn,
        "migration_tickets",
        [
            {
                "ticket_id": row["ticket_id"],
                "from_number": row["from_number"],
                "to_number": row["to_number"],
                "signed_at": row["signed_at"],
                "effective_at": row["effective_at"],
                "state": row["state"],
                "note": row.get("note", ""),
            }
            for row in dataset["tickets"]
        ],
    )
    _insert_many(
        conn,
        "pending_candidates",
        [
            {
                "candidate_id": row["candidate_id"],
                "number": row["number"],
                "note": row.get("note", ""),
            }
            for row in dataset.get("pending_candidates", [])
        ],
    )
    _insert_many(
        conn,
        "service_accounts",
        [
            {
                "account_id": row["account_id"],
                "number": row["number"],
                "service_date": row["service_date"],
                "review_status": row["review_status"],
                "reviewed_at": row["reviewed_at"],
            }
            for row in dataset["service_accounts"]
        ],
    )
    _insert_many(
        conn,
        "report_editions",
        [
            {
                "edition_id": row["edition_id"],
                "label": row["label"],
                "issued_at": row["issued_at"],
                "signed_at": row["signed_at"],
                "previous_edition_id": row.get("previous_edition_id"),
                "policy": row["policy"],
                "attribution": row["attribution"],
                "window_from": row["window_from"],
                "window_to": row["window_to"],
                "note": row.get("note", ""),
            }
            for row in dataset["editions"]
        ],
    )
    _insert_many(
        conn,
        "edition_identities",
        [
            {
                "edition_id": row["edition_id"],
                "identity_id": row["identity_id"],
                "attribution_number": row["attribution_number"],
                "state": row["state"],
            }
            for row in dataset["edition_identities"]
        ],
    )
    _insert_many(
        conn,
        "edition_scenarios",
        [
            {
                "edition_id": row["edition_id"],
                "scenario_id": row["scenario_id"],
                "label": row["label"],
                "canonical": int(row["canonical"]),
                "reason": row["reason"],
            }
            for row in dataset["edition_scenarios"]
        ],
    )
    _insert_many(
        conn,
        "edition_tickets",
        [
            {
                "edition_id": row["edition_id"],
                "scenario_id": row["scenario_id"],
                "ticket_id": row["ticket_id"],
                "applied": int(row["applied"]),
                "note": row.get("note", ""),
            }
            for row in dataset["edition_tickets"]
        ],
    )
    _insert_many(
        conn,
        "edition_aliases",
        [
            {
                "edition_id": row["edition_id"],
                "scenario_id": row["scenario_id"],
                "from_identity_id": row["from_identity_id"],
                "to_identity_id": row["to_identity_id"],
                "note": row.get("note", ""),
            }
            for row in dataset.get("edition_aliases", [])
        ],
    )


def _read_ledger(conn: sqlite3.Connection):
    identities = [
        Identity(*row)
        for row in conn.execute(
            "SELECT identity_id, display_name, kind FROM identities"
        )
    ]
    numbers = [
        Number(*row)
        for row in conn.execute(
            "SELECT number, identity_id, kind, valid_from, valid_to "
            "FROM numbers"
        )
    ]
    confirmations = [
        Confirmation(*row)
        for row in conn.execute(
            "SELECT confirmation_id, identity_id, state, signed_at, "
            "effective_from, effective_to, note FROM identity_confirmations"
        )
    ]
    tickets = [
        Ticket(*row)
        for row in conn.execute(
            "SELECT ticket_id, from_number, to_number, signed_at, "
            "effective_at, state, note FROM migration_tickets"
        )
    ]
    editions = [
        Edition(*row)
        for row in conn.execute(
            "SELECT edition_id, label, issued_at, signed_at, "
            "previous_edition_id, policy, attribution, window_from, "
            "window_to, note FROM report_editions ORDER BY signed_at, edition_id"
        )
    ]
    accounts = [
        Account(*row)
        for row in conn.execute(
            "SELECT account_id, number, service_date, review_status, "
            "reviewed_at FROM service_accounts"
        )
    ]
    return identities, numbers, confirmations, tickets, editions, accounts


def _scenario_tickets(
    conn: sqlite3.Connection,
    edition: Edition,
    scenario_id: str,
    tickets: list[Ticket],
) -> dict[str, Ticket]:
    applied = {
        row[0]: bool(row[1])
        for row in conn.execute(
            "SELECT ticket_id, applied FROM edition_tickets "
            "WHERE edition_id = ? AND scenario_id = ?",
            [edition.edition_id, scenario_id],
        )
    }
    result = {}
    for ticket in tickets:
        if not applied.get(ticket.ticket_id):
            continue
        if ticket.state != "valid" or not _signed_by(ticket.signed_at, edition):
            continue
        result[ticket.from_number] = ticket
    return result


def _confirmed_identities(
    confirmations: list[Confirmation], edition: Edition, day: datetime.date
) -> set[str]:
    active = set()
    for confirmation in confirmations:
        if confirmation.state != "confirmed":
            continue
        if not _signed_by(confirmation.signed_at, edition):
            continue
        if _in_interval(
            day, confirmation.effective_from, confirmation.effective_to
        ):
            active.add(confirmation.identity_id)
    return active


def _pending_identities(
    confirmations: list[Confirmation], day: datetime.date
) -> set[str]:
    return {
        confirmation.identity_id
        for confirmation in confirmations
        if confirmation.state == "pending"
        and _in_interval(
            day, confirmation.effective_from, confirmation.effective_to
        )
    }


def _item_attribution(
    conn: sqlite3.Connection, edition_id: str, identity_id: str
) -> str | None:
    row = conn.execute(
        "SELECT attribution_number FROM edition_identities "
        "WHERE edition_id = ? AND identity_id = ?",
        [edition_id, identity_id],
    ).fetchone()
    return row[0] if row else None


def _materialise_scenario(
    conn: sqlite3.Connection,
    edition: Edition,
    scenario_id: str,
    identities: list[Identity],
    numbers: list[Number],
    confirmations: list[Confirmation],
    tickets: list[Ticket],
    accounts: list[Account],
    edition_identities: list[tuple[str, str, str]],
) -> None:
    identity_by_id = {identity.identity_id: identity for identity in identities}
    number_by_id = {number.number: number for number in numbers}
    ticket_map = _scenario_tickets(conn, edition, scenario_id, tickets)
    aliases = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT from_identity_id, to_identity_id FROM edition_aliases "
            "WHERE edition_id = ? AND scenario_id = ?",
            [edition.edition_id, scenario_id],
        )
    }
    attribution_map = {
        identity_id: attribution
        for identity_id, attribution, state in edition_identities
        if state == "confirmed"
    }

    def attribution_for(identity_id: str, day_obj: datetime.date) -> str | None:
        if edition.policy == "legacy":
            return attribution_map.get(identity_id)
        number = _number_for_identity(
            identity_id, day_obj, numbers, edition.policy
        )
        return number.number if number else attribution_map.get(identity_id)

    for day in _days(edition.window_from, edition.window_to):
        day_obj = _day(day)
        confirmed = _confirmed_identities(confirmations, edition, day_obj)
        pending = _pending_identities(confirmations, day_obj)
        approved_by_number = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT number, account_id FROM service_accounts "
                "WHERE service_date = ? AND review_status = 'approved'",
                [day],
            )
        }

        covered: dict[str, set[str]] = defaultdict(set)
        pending_numbers: dict[str, list[str]] = defaultdict(list)
        resolution_rows = []

        # Insert the denominator row for every active confirmed channel.
        for identity in identities:
            group_id = identity.identity_id
            if group_id in aliases:
                continue
            if group_id not in confirmed:
                continue
            attribution = attribution_for(group_id, day_obj)
            if attribution is None:
                continue
            conn.execute(
                "INSERT INTO report_daily (edition_id, service_date, "
                "scenario_id, group_id, attribution, current_number, "
                "denominator, numerator, status, lower_num, upper_num, "
                "lower_den, upper_den, note) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'uncovered', 0, 0, 1, 1, "
                "'no approved service account on this date')",
                [
                    edition.edition_id,
                    day,
                    scenario_id,
                    group_id,
                    attribution,
                    attribution,
                ],
            )

        # Resolve each approved account through the scenario's tickets once.
        for number, account_infos in approved_by_number.items():
            resolved, chain = _ticket_chain(
                number, day_obj, ticket_map, number_by_id
            )
            resolved_owner = number_by_id[resolved].identity_id
            resolved_identity = aliases.get(resolved_owner, resolved_owner)
            if resolved_identity in confirmed:
                covered[resolved_identity].add(account_infos)
                state = "confirmed"
                note = f"{number} -> {resolved} ({'>'.join(chain) or 'no ticket'})"
            elif resolved_identity in pending:
                pending_numbers[resolved_identity].append(number)
                state = "pending"
                note = (
                    f"{number} -> {resolved} "
                    f"({'>'.join(chain) or 'no ticket'}); "
                    "identity is not formally confirmed"
                )
            else:
                state = "out_of_scope"
                note = (
                    f"{number} -> {resolved} "
                    f"({'>'.join(chain) or 'no ticket'}); "
                    "no active signed confirmation"
                )
            resolution_rows.append(
                {
                    "edition_id": edition.edition_id,
                    "service_date": day,
                    "scenario_id": scenario_id,
                    "number": number,
                    "resolved_number": resolved,
                    "resolved_identity_id": resolved_identity,
                    "group_id": resolved_identity,
                    "ticket_id": chain[-1] if chain else None,
                    "state": state,
                    "review_status": "approved",
                    "note": note,
                }
            )

        _insert_many(conn, "report_resolution", resolution_rows)

        for group_id, account_ids in covered.items():
            if group_id not in confirmed or group_id in aliases:
                continue
            conn.execute(
                "UPDATE report_daily SET numerator = 1, status = 'covered', "
                "lower_num = 1, upper_num = 1, "
                "note = 'at least one approved service account; "
                'multiple accounts count once\' '
                "WHERE edition_id = ? AND service_date = ? "
                "AND scenario_id = ? AND group_id = ?",
                [edition.edition_id, day, scenario_id, group_id],
            )

        for group_id, numbers_seen in pending_numbers.items():
            if not numbers_seen or group_id in aliases:
                continue
            conn.execute(
                "INSERT INTO report_pending (edition_id, service_date, "
                "scenario_id, group_id, numbers, reason, lower_num, upper_num, "
                "lower_den, upper_den, note) VALUES (?, ?, ?, ?, ?, "
                "'unconfirmed_identity', 0, 1, 0, 1, "
                "'candidate would add one confirmed channel and one covered "
                "account if approved')",
                [
                    edition.edition_id,
                    day,
                    scenario_id,
                    group_id,
                    json.dumps(sorted(set(numbers_seen))),
                ],
            )


def _insert_conflicts(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """
        SELECT edition_id, service_date, group_id,
               min(lower_den) AS lower_den, max(upper_den) AS upper_den,
               min(lower_num) AS lower_num, max(upper_num) AS upper_num,
               count(DISTINCT scenario_id) AS scenario_count
        FROM (
            SELECT edition_id, service_date, scenario_id, group_id,
                   lower_den, upper_den, lower_num, upper_num
            FROM report_daily
            UNION ALL
            SELECT edition_id, service_date, scenario_id, group_id,
                   lower_den, upper_den, lower_num, upper_num
            FROM report_pending
        )
        GROUP BY edition_id, service_date, group_id
        HAVING count(DISTINCT scenario_id) > 1
        AND (min(lower_den) != max(upper_den)
             OR min(lower_num) != max(upper_num))
        """
    ).fetchall()
    canonical = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT edition_id, scenario_id FROM edition_scenarios "
            "WHERE canonical = 1"
        )
    }
    insert_rows = []
    for row in rows:
        (
            edition_id,
            service_date,
            group_id,
            lower_den,
            upper_den,
            lower_num,
            upper_num,
            scenario_count,
        ) = row
        canonical_scenario = canonical.get(edition_id)
        if not canonical_scenario:
            continue
        canonical_row = conn.execute(
            "SELECT denominator, numerator FROM report_daily "
            "WHERE edition_id = ? AND service_date = ? AND scenario_id = ? "
            "AND group_id = ?",
            [edition_id, service_date, canonical_scenario, group_id],
        ).fetchone()
        if canonical_row is None:
            continue
        numbers = [
            item[0]
            for item in conn.execute(
                "SELECT number FROM report_resolution "
                "WHERE edition_id = ? AND service_date = ? "
                "AND group_id = ? GROUP BY number ORDER BY number",
                [edition_id, service_date, group_id],
            )
        ]
        insert_rows.append(
            {
                "edition_id": edition_id,
                "service_date": service_date,
                "group_id": group_id,
                "numbers": json.dumps(numbers),
                "canonical_scenario_id": canonical_scenario,
                "canonical_denominator": canonical_row[0],
                "canonical_numerator": canonical_row[1],
                "lower_num": lower_num,
                "upper_num": upper_num,
                "lower_den": lower_den,
                "upper_den": upper_den,
                "note": (
                    f"{scenario_count} scenarios disagree; review both exact "
                    "outcomes in report_scenario_changes"
                ),
            }
        )
    _insert_many(conn, "report_conflict", insert_rows)


def _canonical_scenario(conn: sqlite3.Connection, edition_id: str) -> str:
    row = conn.execute(
        "SELECT scenario_id FROM edition_scenarios "
        "WHERE edition_id = ? AND canonical = 1",
        [edition_id],
    ).fetchone()
    return row[0] if row else ""


def _insert_edition_changes(conn: sqlite3.Connection) -> None:
    for edition_id, previous_id in conn.execute(
        "SELECT edition_id, previous_edition_id FROM report_editions "
        "WHERE previous_edition_id IS NOT NULL"
    ).fetchall():
        canonical_new = _canonical_scenario(conn, edition_id)
        canonical_old = _canonical_scenario(conn, previous_id)
        previous_window = conn.execute(
            "SELECT window_from, window_to FROM report_editions "
            "WHERE edition_id = ?",
            [previous_id],
        ).fetchone()
        current_window = conn.execute(
            "SELECT window_from, window_to FROM report_editions "
            "WHERE edition_id = ?",
            [edition_id],
        ).fetchone()
        start = max(previous_window[0], current_window[0])
        end = min(previous_window[1], current_window[1])
        date_filter = "service_date >= ? AND service_date <= ?"
        before = {
            (row[0], row[1]): row[2:]
            for row in conn.execute(
                "SELECT service_date, group_id, denominator, numerator, "
                "attribution FROM report_daily WHERE edition_id = ? "
                "AND scenario_id = ? AND " + date_filter,
                [previous_id, canonical_old, start, end],
            )
        }
        after = {
            (row[0], row[1]): row[2:]
            for row in conn.execute(
                "SELECT service_date, group_id, denominator, numerator, "
                "attribution FROM report_daily WHERE edition_id = ? "
                "AND scenario_id = ? AND " + date_filter,
                [edition_id, canonical_new, start, end],
            )
        }
        rows = []
        for key in sorted(set(before) | set(after)):
            old, new = before.get(key), after.get(key)
            if old == new:
                continue
            service_date, group_id = key
            kind = (
                "added"
                if old is None
                else "removed"
                if new is None
                else "changed"
            )
            rows.append(
                {
                    "edition_id": edition_id,
                    "against_edition_id": previous_id,
                    "service_date": service_date,
                    "group_id": group_id,
                    "before_denominator": old[0] if old else None,
                    "before_numerator": old[1] if old else None,
                    "before_attribution": old[2] if old else None,
                    "after_denominator": new[0] if new else 0,
                    "after_numerator": new[1] if new else 0,
                    "after_attribution": new[2] if new else "",
                    "change_kind": kind,
                    "reason": (
                        "attribution or coverage differs from previous edition"
                        if kind == "changed"
                        else f"group {kind} relative to previous edition"
                    ),
                }
            )
        _insert_many(conn, "edition_changes", rows)


def materialise_reports(conn: sqlite3.Connection) -> None:
    for table in (
        "report_resolution",
        "report_daily",
        "report_pending",
        "report_conflict",
        "edition_changes",
    ):
        conn.execute(f"DELETE FROM {table}")
    identities, numbers, confirmations, tickets, editions, accounts = _read_ledger(
        conn
    )
    for edition in editions:
        edition_identities = [
            tuple(row)
            for row in conn.execute(
                "SELECT identity_id, attribution_number, state "
                "FROM edition_identities WHERE edition_id = ?",
                [edition.edition_id],
            )
        ]
        scenarios = [
            row[0]
            for row in conn.execute(
                "SELECT scenario_id FROM edition_scenarios "
                "WHERE edition_id = ? ORDER BY canonical DESC, scenario_id",
                [edition.edition_id],
            )
        ]
        for scenario_id in scenarios:
            _materialise_scenario(
                conn,
                edition,
                scenario_id,
                identities,
                numbers,
                confirmations,
                tickets,
                accounts,
                edition_identities,
            )
    _insert_conflicts(conn)
    _insert_edition_changes(conn)


def build_database(path: str | pathlib.Path, dataset: dict[str, Any]) -> None:
    target = pathlib.Path(path)
    if target.exists():
        target.unlink()
    conn = sqlite3.connect(target)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        create_schema(conn)
        load_dataset(conn, dataset)
        materialise_reports(conn)
        conn.commit()
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset", default=str(pathlib.Path(__file__).with_name("sample.json"))
    )
    parser.add_argument(
        "--output",
        default=str(pathlib.Path(__file__).with_name("coverage.sqlite3")),
    )
    args = parser.parse_args(argv)
    build_database(args.output, json.loads(pathlib.Path(args.dataset).read_text()))
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
