import pathlib

import pytest

import feedparser
from feedparser.columns import (
    DEFAULT,
    ENTRY,
    EXPLICIT,
    FEED,
    SOURCE,
    Catalog,
    build_catalog,
)

FIXTURES = pathlib.Path("tests/fixtures/category_catalog")

TOPICS = "https://example.com/topics"
NEWS = (TOPICS, "News")
WORLD = (TOPICS, "World")
WIRE = (TOPICS, "Wire")


def _catalog(*names: str) -> tuple[Catalog, list]:
    paths = [FIXTURES / name for name in names]
    return build_catalog(paths)


def _by_record(catalog, revision=None):
    result = {}
    for association in catalog.associations(revision=revision):
        result.setdefault(association.record, []).append(association)
    return result


def test_default_revision_rss_assignments():
    catalog, _ = _catalog("rss_default_v1.rss")

    assert catalog.current_count() == 2
    assert {a.column for a in catalog.associations()} == {NEWS}

    by_record = _by_record(catalog)
    assert set(by_record) == {"story-1", "story-2"}
    for record in by_record.values():
        assert len(record) == 1
        assert record[0].level == FEED
        assert record[0].kind == DEFAULT
    assert catalog.recompute() == [("story-1", 1), ("story-2", 1)]


def test_default_revision_moves_only_default_records():
    catalog, _ = _catalog("rss_default_v1.rss", "rss_default_v2.rss")

    assert catalog.associations(record="story-1", revision=1)[0].column == NEWS
    assert catalog.associations(record="story-1", revision=2)[0].column == WORLD

    assert catalog.recompute() == [("story-1", 2), ("story-2", 2)]

    assert catalog.counts(1) == {NEWS: {EXPLICIT: 0, DEFAULT: 2}}
    assert catalog.counts(2) == {WORLD: {EXPLICIT: 0, DEFAULT: 2}}


def test_explicit_topic_survives_default_rename():
    catalog, _ = _catalog(
        "atom_entries_first_v2.atom",
        "atom_entries_first_v3.atom",
    )

    explicit = catalog.associations("story-explicit")
    assert len(explicit) == 1
    assert explicit[0].column == NEWS
    assert explicit[0].level == ENTRY
    assert explicit[0].kind == EXPLICIT

    # The default was renamed from News to World, but the explicit filing
    # must not follow it.
    assert catalog.associations("story-explicit", revision=1)[0].column == NEWS
    assert catalog.associations("story-explicit", revision=2)[0].column == NEWS

    assert catalog.recompute() == [
        ("story-late", 2),
        ("story-source", 2),
    ]


def test_entries_before_parent_category():
    catalog, parsed = _catalog("atom_entries_first_v1.atom")
    assert parsed[0].feed.get("tags") is None

    by_record = _by_record(catalog)
    assert "story-late" not in by_record
    assert by_record["story-explicit"][0].kind == EXPLICIT

    catalog, parsed = _catalog(
        "atom_entries_first_v1.atom",
        "atom_entries_first_v2.atom",
    )
    # The parent category arrived in revision 2; only the entry that had been
    # waiting for it changes.
    assert catalog.recompute() == [
        ("story-late", 2),
        ("story-source", 2),
    ]
    assert catalog.associations("story-late", revision=1) == []
    late = catalog.associations("story-late")
    assert [a.kind for a in late] == [DEFAULT]
    assert late[0].column == NEWS


def test_source_topic_is_retained_but_not_a_default():
    catalog, _ = _catalog("atom_entries_first_v2.atom")

    source = catalog.associations("story-source", level=SOURCE)
    assert len(source) == 1
    assert source[0].column == WIRE
    assert source[0].kind == EXPLICIT

    # The entry's own filing is still the feed default, not the source topic.
    default = catalog.associations("story-source", level=FEED)
    assert [a.column for a in default] == [NEWS]
    assert default[0].kind == DEFAULT


def test_duplicate_story_keeps_explicit_and_default_provenance():
    catalog, _ = _catalog("atom_entries_first_v2.atom")

    duplicate = catalog.associations("story-duplicate")
    assert {(a.kind, a.column) for a in duplicate} == {
        (EXPLICIT, NEWS),
        (DEFAULT, NEWS),
    }
    explicit = [a for a in duplicate if a.kind == EXPLICIT]
    default = [a for a in duplicate if a.kind == DEFAULT]
    assert len(explicit) == 1
    assert len(default) == 1
    assert explicit[0].level == ENTRY
    assert default[0].level == FEED


def test_counts_track_explicit_and_default_separately():
    catalog, _ = _catalog("atom_entries_first_v2.atom")

    counts = catalog.counts()
    assert counts[NEWS] == {EXPLICIT: 2, DEFAULT: 3}
    assert counts[WIRE] == {EXPLICIT: 1, DEFAULT: 0}

    assert catalog.current_count() == 6


def test_history_is_queryable_per_revision():
    catalog, _ = _catalog(
        "atom_entries_first_v2.atom",
        "atom_entries_first_v3.atom",
    )

    assert catalog.history(NEWS) == [
        (1, {EXPLICIT: 2, DEFAULT: 3}),
        (2, {EXPLICIT: 2, DEFAULT: 0}),
    ]
    assert catalog.history(WIRE) == [
        (1, {EXPLICIT: 1, DEFAULT: 0}),
        (2, {EXPLICIT: 1, DEFAULT: 0}),
    ]
    assert WORLD not in catalog.counts(1)
    assert catalog.counts(2)[WORLD] == {EXPLICIT: 0, DEFAULT: 3}


def test_unknown_revision_is_rejected():
    catalog, _ = _catalog("atom_entries_first_v2.atom")
    with pytest.raises(ValueError):
        catalog.associations(revision=2)


def test_namespace_provenance_is_preserved():
    xml = (
        '<rss version="2.0" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:itunes="http://www.itunes.com/DTDs/Podcast-1.0.dtd">'
        "<channel>"
        "<category>News</category>"
        "<dc:subject>News</dc:subject>"
        '<itunes:category text="News"/>'
        "<item><title>Story</title></item>"
        "</channel></rss>"
    )
    parsed = feedparser.parse(xml)
    catalog = Catalog()
    catalog.ingest(parsed)

    columns = {a.column for a in catalog.associations()}
    assert columns == {(None, "News"), ("http://www.itunes.com/", "News")}

    defaults = catalog.associations(record="position:0", kind=DEFAULT)
    assert {a.column for a in defaults} == columns


def test_record_added_after_parent_column_gets_default():
    catalog, _ = _catalog("atom_entries_first_v1.atom")

    # A record that only shows up after the parent category exists is filed by
    # the default in the revision in which it first appears.
    assert catalog.associations("story-late") == []

    catalog, _ = _catalog(
        "atom_entries_first_v2.atom",
        "atom_entries_first_v3.atom",
    )
    late = catalog.associations("story-late", revision=1)
    assert [a.column for a in late] == [NEWS]
    assert late[0].kind == DEFAULT
    assert catalog.recompute()[0] == ("story-late", 2)
    assert "story-explicit" not in dict(catalog.recompute())


def test_source_and_entry_provenance_coexist():
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        '<category term="Default" scheme="https://example.com/topics"/>'
        "<entry>"
        '<category term="Filed" scheme="https://example.com/topics"/>'
        "<source>"
        '<category term="Wire" scheme="https://example.com/topics"/>'
        "</source>"
        "</entry>"
        "</feed>"
    )
    parsed = feedparser.parse(xml)
    catalog = Catalog()
    catalog.ingest(parsed)

    association = catalog.associations("position:0")
    assert {(a.level, a.column) for a in association} == {
        (ENTRY, (TOPICS, "Filed")),
        (SOURCE, (TOPICS, "Wire")),
    }
    counts = catalog.counts()
    assert counts[(TOPICS, "Filed")] == {EXPLICIT: 1, DEFAULT: 0}
    assert counts[(TOPICS, "Wire")] == {EXPLICIT: 1, DEFAULT: 0}
    assert (TOPICS, "Default") not in counts
