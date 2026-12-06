"""End-to-end replay of supplier column handoffs."""

from __future__ import annotations

import dataclasses

import pytest

from tests.handoff_helpers import A, B, replay, summarize, workspace_feed

ISSUE = "2026-49"
OLD_ISSUE = "2026-48"
PAGE_2 = f"https://example.test/world/{ISSUE}/2"
PAGE_4 = f"https://example.test/world/{ISSUE}/4"
OLD_PAGE_2 = f"https://example.test/world/{OLD_ISSUE}/2"


OLD_CONTINUATION = workspace_feed(
    "world",
    OLD_ISSUE,
    2,
    1,
    entries=[
        (
            "e-old",
            "Old C",
            "https://example.test/entry/old-c",
            "w-old",
            "Wire Old",
            "https://wire.test/old",
        )
    ],
)
OLD_FRONT = workspace_feed(
    "world",
    OLD_ISSUE,
    1,
    1,
    title="Weekly World (old)",
    entries=[A],
    next_href=OLD_PAGE_2,
)

FRONT = workspace_feed(
    "world",
    ISSUE,
    1,
    1,
    title="Weekly World",
    entries=[A, B],
    next_href=PAGE_2,
)
CONTINUATION = workspace_feed(
    "world",
    ISSUE,
    2,
    1,
    entries=[
        (
            "e-c",
            "C",
            "https://example.test/entry/c",
            "w-three",
            "Wire Three",
            "https://wire.test/three",
        ),
        (
            "e-d",
            "D",
            "https://example.test/entry/d",
            "w-four",
            "Wire Four",
            "https://wire.test/four",
        ),
    ],
)


def current_issue_revision(*, next_href: str | None = None) -> str:
    """Revision 2 of page 2: withdraw C and switch D's source to Wire Five."""

    return workspace_feed(
        "world",
        ISSUE,
        2,
        2,
        entries=[
            (
                "e-d",
                "D",
                "https://example.test/entry/d",
                "w-five",
                "Wire Five",
                "https://wire.test/five",
            )
        ],
        withdraw=["e-c"],
        next_href=next_href,
        replaces=2,
    )


OTHER_COLUMN = workspace_feed(
    "books",
    ISSUE,
    1,
    1,
    title="Weekly World",
    entries=[
        A,
        (
            "e-x",
            "X",
            "https://example.test/entry/x",
            "w-six",
            "Wire Six",
            "https://wire.test/six",
        ),
    ],
)


def test_named_pages_produce_one_edition():
    handoff = replay([FRONT, CONTINUATION])
    current = handoff.read("world", ISSUE)

    assert summarize(current) == {
        "title": "Weekly World",
        "entries": [
            ("e-a", "A", 1, "Wire One"),
            ("e-b", "B", 1, "Wire Two"),
            ("e-c", "C", 2, "Wire Three"),
            ("e-d", "D", 2, "Wire Four"),
        ],
        "sources": ["Wire One", "Wire Two", "Wire Three", "Wire Four"],
        "pages": [1, 2],
        "published": True,
        "complete": True,
        "diagnostics": [],
        "sequence": 1,
        "historical": False,
    }


def test_title_comes_only_from_signed_front_page():
    handoff = replay([FRONT, CONTINUATION])
    current = handoff.read("world", ISSUE)

    assert current.title == "Weekly World"
    assert "Weekly World" not in {entry.title for entry in current.entries}


def test_other_column_with_same_title_and_entry_link_is_not_evidence():
    handoff = replay([FRONT, OTHER_COLUMN, CONTINUATION])

    world = handoff.read("world", ISSUE)
    books = handoff.read("books", ISSUE)

    assert [entry.id for entry in world.entries] == ["e-a", "e-b", "e-c", "e-d"]
    assert [entry.id for entry in books.entries] == ["e-a", "e-x"]
    assert books.title == "Weekly World"


def test_front_correction_without_title_keeps_title_and_withdraws_own_entry():
    replacement = (
        "e-e",
        "E",
        "https://example.test/entry/e",
        "w-seven",
        "Wire Seven",
        "https://wire.test/seven",
    )
    revision = workspace_feed(
        "world",
        ISSUE,
        1,
        2,
        title=None,
        entries=[replacement],
        withdraw=["e-b"],
        next_href=PAGE_2,
        replaces=1,
    )
    handoff = replay([FRONT, CONTINUATION, revision])
    current = handoff.read("world", ISSUE)

    assert current.title == "Weekly World"
    assert [entry.id for entry in current.entries] == [
        "e-a",
        "e-e",
        "e-c",
        "e-d",
    ]
    assert "e-b" not in {entry.id for entry in current.entries}


@pytest.mark.parametrize(
    "arrival_order",
    [
        (FRONT, CONTINUATION, "revision"),
        (CONTINUATION, "revision", FRONT),
        ("revision", CONTINUATION, FRONT),
        ("revision", FRONT, CONTINUATION),
    ],
)
def test_continuation_revision_withdraws_and_switches_source(
    arrival_order,
):
    revision = current_issue_revision()
    pages = [revision if item == "revision" else item for item in arrival_order]
    handoff = replay(pages)
    current = handoff.read("world", ISSUE)

    assert summarize(current)["entries"] == [
        ("e-a", "A", 1, "Wire One"),
        ("e-b", "B", 1, "Wire Two"),
        ("e-d", "D", 2, "Wire Five"),
    ]
    assert current.title == "Weekly World"
    assert [source.title for source in current.sources] == [
        "Wire One",
        "Wire Two",
        "Wire Five",
    ]
    assert current.published is True
    assert current.complete is True
    assert current.diagnostics == ()


def test_old_page_is_readable_after_revision_replaces_it():
    revision = current_issue_revision()
    handoff = replay([FRONT, CONTINUATION, revision])
    old_page = handoff.read_page("world", ISSUE, 2, revision=1)
    new_page = handoff.read_page("world", ISSUE, 2)

    assert old_page is not None
    assert [(entry.id, entry.source.title) for entry in old_page.entries] == [
        ("e-c", "Wire Three"),
        ("e-d", "Wire Four"),
    ]
    assert new_page is not None
    assert [(entry.id, entry.source.title) for entry in new_page.entries] == [
        ("e-d", "Wire Five")
    ]
    assert new_page.withdrawals == ("e-c",)


def test_old_issue_continuation_arriving_first_is_not_merged():
    handoff = replay([OLD_CONTINUATION, OLD_FRONT, FRONT, CONTINUATION])

    current = handoff.read("world", ISSUE)
    old = handoff.read("world", OLD_ISSUE)

    assert [entry.id for entry in current.entries] == ["e-a", "e-b", "e-c", "e-d"]
    assert [entry.id for entry in old.entries] == ["e-a", "e-old"]
    assert old.published is True


def test_late_old_revision_is_readable_but_does_not_change_current_page():
    revision = current_issue_revision()
    handoff = replay([revision, FRONT, CONTINUATION])

    current = handoff.read("world", ISSUE)
    result = handoff.ingest(CONTINUATION)
    old_page = handoff.read_page("world", ISSUE, 2, revision=1)

    assert result.superseded is True
    assert [entry.id for entry in current.entries] == ["e-a", "e-b", "e-d"]
    assert old_page is not None
    assert [entry.id for entry in old_page.entries] == ["e-c", "e-d"]
    assert handoff.read_page("world", ISSUE, 2).declaration.revision == 2


def test_missing_page_is_reported_while_last_publication_stays_readable():
    page_4 = workspace_feed(
        "world",
        ISSUE,
        4,
        1,
        entries=[
            (
                "e-f",
                "F",
                "https://example.test/entry/f",
                "w-eight",
                "Wire Eight",
                "https://wire.test/eight",
            ),
        ],
    )
    handoff = replay([FRONT, CONTINUATION])
    published = handoff.read("world", ISSUE)
    assert published.published is True
    assert [entry.id for entry in published.entries] == ["e-a", "e-b", "e-c", "e-d"]

    handoff.ingest(page_4)
    edition = handoff.read("world", ISSUE)
    composed = handoff.compose("world", ISSUE)

    assert [entry.id for entry in edition.entries] == ["e-a", "e-b", "e-c", "e-d"]
    assert edition.published is True
    assert [item.code for item in edition.diagnostics] == ["missing_page"]
    assert [item.page for item in edition.diagnostics] == [3]
    assert composed.published is False
    assert composed.pages == (1, 2, 4)


def test_conflicting_same_revision_keeps_last_publication_and_reports_conflict():
    handoff = replay([FRONT, CONTINUATION])
    conflicting = workspace_feed(
        "world",
        ISSUE,
        2,
        1,
        entries=[
            (
                "e-z",
                "Z",
                "https://example.test/entry/z",
                "w-nine",
                "Wire Nine",
                "https://wire.test/nine",
            ),
        ],
    )
    result = handoff.ingest(conflicting)

    assert result.accepted is True
    edition = handoff.read("world", ISSUE)
    composed = handoff.compose("world", ISSUE)

    assert [entry.id for entry in edition.entries] == ["e-a", "e-b", "e-c", "e-d"]
    assert edition.published is True
    current_diagnostics = [item.code for item in edition.diagnostics]
    assert current_diagnostics == ["conflict"]
    assert composed.published is False
    assert [item.code for item in composed.diagnostics] == ["conflict"]
    assert [entry.id for entry in composed.entries] == ["e-a", "e-b"]


def test_history_keeps_each_published_state():
    revision = workspace_feed(
        "world",
        ISSUE,
        1,
        2,
        title=None,
        entries=[
            (
                "e-e",
                "E",
                "https://example.test/entry/e",
                "w-seven",
                "Wire Seven",
                "https://wire.test/seven",
            )
        ],
        withdraw=["e-b"],
        next_href=PAGE_2,
        replaces=1,
    )
    handoff = replay([FRONT, CONTINUATION, revision])
    history = handoff.history("world", ISSUE)

    assert len(history) == 2
    assert [entry.id for entry in history[0].entries] == [
        "e-a",
        "e-b",
        "e-c",
        "e-d",
    ]
    assert [entry.id for entry in history[1].entries] == [
        "e-a",
        "e-e",
        "e-c",
        "e-d",
    ]
    assert [snapshot.sequence for snapshot in history] == [1, 2]


def test_old_edition_read_before_correction_is_stable():
    revision = current_issue_revision()
    handoff = replay([FRONT, CONTINUATION])
    old = handoff.read("world", ISSUE)
    snapshot = dataclasses.replace(old)
    handoff.ingest(revision)

    assert [entry.id for entry in old.entries] == ["e-a", "e-b", "e-c", "e-d"]
    assert [entry.id for entry in snapshot.entries] == [
        "e-a",
        "e-b",
        "e-c",
        "e-d",
    ]
    assert [entry.id for entry in handoff.read("world", ISSUE).entries] == [
        "e-a",
        "e-b",
        "e-d",
    ]
