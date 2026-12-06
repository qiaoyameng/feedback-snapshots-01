"""Focused unit tests for the local column handoff."""

from __future__ import annotations

from feedparser import ColumnHandoff, parse
from feedparser.handoff import declaration_from_parsed
from tests.handoff_helpers import (
    A,
    B,
    parse as parse_page,
    replay,
    workspace_feed,
)

ISSUE = "2026-49"
PAGE_2 = f"https://example.test/world/{ISSUE}/2"


def test_declaration_reads_separate_elements():
    declaration, diagnostics = declaration_from_parsed(
        parse(
            workspace_feed(
                "world",
                ISSUE,
                1,
                3,
                title="Front",
                entries=[A],
                next_href=PAGE_2,
            )
        )
    )

    assert declaration is not None
    assert declaration.column == "world"
    assert declaration.issue == ISSUE
    assert declaration.page == 1
    assert declaration.revision == 3
    assert declaration.signed is True
    assert declaration.signed_by == "desk-a"
    assert declaration.self_url == f"https://example.test/world/{ISSUE}/1"
    assert declaration.next_url == PAGE_2
    assert [entry.id for entry in declaration.entries] == ["e-a"]
    assert diagnostics == ()


def test_undeclared_feed_is_rejected():
    handoff = ColumnHandoff()
    result = handoff.ingest(parse("<feed xmlns='http://www.w3.org/2005/Atom'>" "<title>x</title></feed>"))

    assert result.accepted is False
    assert result.declaration is None
    assert {item.code for item in result.diagnostics} >= {
        "missing_column_declaration",
        "missing_issue_declaration",
        "missing_page_declaration",
    }


def test_duplicate_declaration_is_not_registered_twice():
    handoff = ColumnHandoff()
    front = workspace_feed(
        "world", ISSUE, 1, 1, title="Front", entries=[A, B], next_href=PAGE_2
    )
    continuation = workspace_feed("world", ISSUE, 2, 1, entries=[])

    first = handoff.ingest(parse(front))
    duplicate = handoff.ingest(parse(front))
    handoff.ingest(parse(continuation))

    assert first.accepted is True
    assert duplicate.changed is False
    assert len(handoff.page_revisions("world", ISSUE, 1)) == 1
    edition = handoff.read("world", ISSUE)
    assert [entry.id for entry in edition.entries] == ["e-a", "e-b"]


def test_unsigned_page_is_withheld():
    handoff = replay(
        [
            workspace_feed(
                "world",
                ISSUE,
                1,
                1,
                title="Front",
                entries=[A],
                next_href=PAGE_2,
            ),
            workspace_feed("world", ISSUE, 2, 1, signed=None, entries=[B]),
        ]
    )
    edition = handoff.read("world", ISSUE)

    assert [entry.id for entry in edition.entries] == ["e-a"]
    assert [item.code for item in edition.diagnostics] == ["unsigned_page"]
    assert edition.published is False


def test_chain_link_mismatch_is_reported():
    handoff = replay(
        [
            workspace_feed(
                "world",
                ISSUE,
                1,
                1,
                title="Front",
                entries=[A],
                next_href="https://example.test/world/2026-49/9",
            ),
            workspace_feed("world", ISSUE, 2, 1, entries=[B]),
        ]
    )
    edition = handoff.read("world", ISSUE)

    assert [item.code for item in edition.diagnostics] == ["chain_broken"]
    assert edition.complete is False


def test_edition_as_dict_exposes_entries_sources_and_diagnostics():
    handoff = replay(
        [
            workspace_feed(
                "world",
                ISSUE,
                1,
                1,
                title="Front",
                entries=[A],
                next_href=PAGE_2,
            ),
            workspace_feed("world", ISSUE, 2, 1, entries=[B]),
        ]
    )
    payload = handoff.read("world", ISSUE).as_dict()

    assert payload["column"] == "world"
    assert payload["issue"] == ISSUE
    assert payload["title"] == "Front"
    assert payload["pages"] == [1, 2]
    assert payload["entries"][0]["source"]["title"] == "Wire One"
    assert payload["sources"][0]["title"] == "Wire One"
    assert payload["diagnostics"] == []
    assert payload["published"] is True


def test_revision_withdraw_entry_element_form():
    handoff = replay(
        [
            workspace_feed(
                "world",
                ISSUE,
                1,
                1,
                title="Front",
                entries=[A, B],
                next_href=PAGE_2,
            ),
            workspace_feed("world", ISSUE, 2, 1, entries=[]),
        ]
    )
    revision = (
        f'<feed xmlns="http://www.w3.org/2005/Atom"'
        f' xmlns:fh="https://example.org/ns/column-handoff">'
        f"<title>Front</title>"
        f'<link rel="self" href="https://example.test/world/{ISSUE}/1"/>'
        f'<link rel="next" href="{PAGE_2}"/>'
        f"<fh:column>world</fh:column><fh:issue>{ISSUE}</fh:issue>"
        f"<fh:page>1</fh:page><fh:revision>2</fh:revision>"
        f"<fh:signed>desk-a</fh:signed><fh:withdraw ref=\"e-b\"/>"
        f"<entry><id>e-a</id><title>A</title></entry></feed>"
    )
    handoff.ingest(parse_page(revision))
    edition = handoff.read("world", ISSUE)

    assert [entry.id for entry in edition.entries] == ["e-a"]


def test_unknown_sequence_returns_latest_published_edition():
    handoff = replay(
        [
            workspace_feed(
                "world",
                ISSUE,
                1,
                1,
                title="Front",
                entries=[A],
                next_href=PAGE_2,
            ),
            workspace_feed("world", ISSUE, 2, 1, entries=[B]),
        ]
    )
    edition = handoff.read("world", ISSUE, sequence=99)

    assert edition.sequence == 1
    assert edition.historical is False
    assert [entry.id for entry in edition.entries] == ["e-a", "e-b"]


def test_page_revisions_retains_arrival_order_and_flags():
    handoff = ColumnHandoff()
    front = workspace_feed(
        "world", ISSUE, 1, 1, title="Front", entries=[A], next_href=PAGE_2
    )
    revision = workspace_feed(
        "world", ISSUE, 1, 2, title=None, entries=[B], next_href=PAGE_2
    )
    handoff.ingest(parse(front))
    handoff.ingest(parse(revision))
    handoff.ingest(parse(front))

    revisions = handoff.page_revisions("world", ISSUE, 1)
    assert [item.revision for item in revisions] == [1, 2]
    assert all(item.historical_only is False for item in revisions)


def test_diagnostic_carries_actionable_page_and_expected_values():
    handoff = replay(
        [
            workspace_feed(
                "world",
                ISSUE,
                1,
                1,
                title="Front",
                entries=[A],
                next_href="https://example.test/world/2026-49/9",
            ),
            workspace_feed("world", ISSUE, 2, 1, entries=[B]),
        ]
    )
    diagnostic = handoff.read("world", ISSUE).diagnostics[0]
    payload = diagnostic.as_dict()

    assert payload["code"] == "chain_broken"
    assert payload["page"] == 1
    assert payload["expected"] == f"https://example.test/world/{ISSUE}/2"
    assert payload["actual"] == f"https://example.test/world/{ISSUE}/9"


def test_ingest_without_advance_does_not_publish():
    handoff = ColumnHandoff()
    front = workspace_feed(
        "world", ISSUE, 1, 1, title="Front", entries=[A], next_href=PAGE_2
    )
    handoff.ingest(parse(front))
    continuation = workspace_feed("world", ISSUE, 2, 1, entries=[B])
    result = handoff.ingest(parse(continuation), advance=False)

    assert result.accepted is True
    assert result.changed is False
    assert handoff.read("world", ISSUE).published is False
    assert len(handoff.history("world", ISSUE)) == 0
    assert handoff.compose("world", ISSUE).published is True
