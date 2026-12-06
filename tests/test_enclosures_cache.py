"""Tests for the cached ``FeedParserDict.enclosures`` compatibility entry.

The scenarios mirror the podcast receiver workflow:

* real RSS/Atom samples with a preview (试听), the full feature (正片) and
  ordinary alternate/comment links;
* the same mutable main-feature link shared between two subscription views;
* two read rounds, receiver annotations on read-out objects, a source-link
  ``rel`` flip to ``alternate`` and a newly appended main feature;
* a fixed long fixture with hundreds of ordinary links proving that repeated
  reads on a stable version stop scanning unrelated links.
"""

from __future__ import annotations

import pathlib

import pytest

import feedparser
from feedparser.util import FeedParserDict, _scan_enclosure_links

FIXTURES = pathlib.Path(__file__).parent / "enclosures_fixtures"
RSS_SAMPLE = FIXTURES / "podcast_rss.xml"
ATOM_SAMPLE = FIXTURES / "podcast_atom.xml"
IDENTICAL_SAMPLE = FIXTURES / "identical_enclosures.xml"
LONG_SAMPLE = FIXTURES / "long_episode_atom.xml"

PREVIEW_TAIL = "preview-30s.mp3"
RSS_MAIN_TAIL = "main-feature.mp3"
ATOM_PREVIEW_TAIL = "atom-preview-30s.mp3"
ATOM_MAIN_TAIL = "atom-main-feature.mp3"
NEW_MAIN_TAIL = "new-main-v2.mp3"


def parse_fixture(path: pathlib.Path) -> feedparser.FeedParserDict:
    return feedparser.parse(path.read_text(encoding="utf-8"))


def tails(enclosures) -> list[str]:
    return [enclosure["href"].rsplit("/", 1)[-1] for enclosure in enclosures]


class CountingLinks(list):
    """A links list that records how many times iteration starts."""

    def __init__(self, items):
        super().__init__(items)
        self.iterations = 0

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()


def test_rss_enclosures_keep_fields_order_and_independent_objects():
    entry = parse_fixture(RSS_SAMPLE).entries[0]

    first_read = entry.enclosures
    second_read = entry["enclosures"]

    assert tails(first_read) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert first_read[0] == {
        "href": "https://cdn.podcast.example/ep12/preview-30s.mp3",
        "length": "480000",
        "type": "audio/mpeg",
    }
    assert first_read[1]["href"].endswith(RSS_MAIN_TAIL)
    assert first_read[1]["length"] == "104857600"
    assert first_read[1]["type"] == "audio/mpeg"

    # ``rel`` is a links-only field and is stripped from result objects.
    assert all("rel" not in enclosure for enclosure in first_read)
    assert all(isinstance(enclosure, FeedParserDict) for enclosure in first_read)

    # Every read returns equal-but-independent result objects.
    assert second_read == first_read
    assert second_read is not first_read
    assert second_read[0] is not first_read[0]
    assert second_read[1] is not first_read[1]


def test_identical_enclosures_at_different_positions_are_each_queryable():
    entry = parse_fixture(IDENTICAL_SAMPLE).entries[0]
    links = entry["links"]

    rels = [link["rel"] for link in links]
    enclosure_positions = [
        index for index, rel in enumerate(rels) if rel == "enclosure"
    ]
    assert enclosure_positions == [1, 4]
    assert rels[2:4] == ["alternate", "comments"]

    first_read = entry.enclosures
    second_read = entry.enclosures

    assert len(first_read) == 2
    assert first_read[0] == first_read[1] == second_read[0] == second_read[1]
    assert first_read[0] is not first_read[1]
    assert first_read[0] is not second_read[0]
    assert links[1] is not first_read[0]
    assert links[4] is not first_read[1]

    # Annotating one returned enclosure is a receiver note only.
    first_read[0]["receiver_note"] = "两个相同附件，取位置靠前的试听副本"
    assert "receiver_note" not in first_read[1]
    assert "receiver_note" not in links[1]
    assert "receiver_note" not in links[4]

    fresh_read = entry.enclosures
    assert all("receiver_note" not in enclosure for enclosure in fresh_read)
    assert fresh_read[0] is not first_read[0]
    assert tails(fresh_read) == ["same-clip.mp3", "same-clip.mp3"]


def test_shared_main_link_scenario_two_rounds_flip_and_append():
    rss_entry = parse_fixture(RSS_SAMPLE).entries[0]
    atom_entry = parse_fixture(ATOM_SAMPLE).entries[0]

    rss_links = rss_entry["links"]
    atom_links = atom_entry["links"]

    # The RSS view's real main-feature source link is shared with the Atom
    # subscription view (same mutable object in both links lists).
    shared_main = next(
        link
        for link in rss_links
        if link["rel"] == "enclosure" and link["href"].endswith(RSS_MAIN_TAIL)
    )
    assert isinstance(shared_main, FeedParserDict)
    atom_links.append(shared_main)
    assert any(link is shared_main for link in atom_links)

    # Two read rounds through the native compatibility entry point.
    rss_round_1 = rss_entry.enclosures
    atom_round_1 = atom_entry.enclosures
    rss_round_2 = rss_entry.enclosures
    atom_round_2 = atom_entry.enclosures

    assert tails(rss_round_1) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(rss_round_2) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(atom_round_1) == [
        ATOM_PREVIEW_TAIL,
        ATOM_MAIN_TAIL,
        RSS_MAIN_TAIL,
    ]
    assert tails(atom_round_2) == [
        ATOM_PREVIEW_TAIL,
        ATOM_MAIN_TAIL,
        RSS_MAIN_TAIL,
    ]
    assert rss_round_1 is not rss_round_2
    assert rss_round_1[1] is not rss_round_2[1]
    assert atom_round_1[2] is not atom_round_2[2]

    # Receiver annotations on the read-out attachments must not write back
    # to the source links and must not pollute the next read.
    rss_round_1[1]["note"] = "核价通过，选作正片"
    rss_round_1[0]["note"] = "试听 30 秒，音质合格"
    assert "note" not in shared_main
    assert "note" not in rss_links[1]
    assert "note" not in rss_links[2]
    assert "note" not in rss_round_2[0]
    assert "note" not in rss_round_2[1]

    annotated_rss = rss_entry.enclosures
    assert all("note" not in enclosure for enclosure in annotated_rss)

    # The captured old output remains the receiver's own annotated snapshot
    # with its original fields and order intact.
    assert rss_round_1[1]["note"] == "核价通过，选作正片"
    assert rss_round_1[1]["href"].endswith(RSS_MAIN_TAIL)
    assert tails(rss_round_1) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(atom_round_1) == [
        ATOM_PREVIEW_TAIL,
        ATOM_MAIN_TAIL,
        RSS_MAIN_TAIL,
    ]

    # Convert the shared source link from enclosure to alternate.  Both
    # subscription views must reflect the real relation on their next read.
    shared_main["rel"] = "alternate"
    assert shared_main["rel"] == "alternate"
    assert any(link is shared_main and link["rel"] == "alternate" for link in rss_links)
    assert any(
        link is shared_main and link["rel"] == "alternate" for link in atom_links
    )

    rss_after_flip = rss_entry.enclosures
    atom_after_flip = atom_entry.enclosures
    assert tails(rss_after_flip) == [PREVIEW_TAIL]
    assert tails(atom_after_flip) == [ATOM_PREVIEW_TAIL, ATOM_MAIN_TAIL]

    # Old outputs captured before the flip keep their previous order/content.
    assert tails(rss_round_1) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(rss_round_2) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(atom_round_1) == [
        ATOM_PREVIEW_TAIL,
        ATOM_MAIN_TAIL,
        RSS_MAIN_TAIL,
    ]
    assert tails(atom_round_2) == [
        ATOM_PREVIEW_TAIL,
        ATOM_MAIN_TAIL,
        RSS_MAIN_TAIL,
    ]

    # Add a brand-new main feature to the RSS view only (appended at end).
    new_main = FeedParserDict(
        rel="enclosure",
        href="https://cdn.podcast.example/ep12/new-main-v2.mp3",
        type="audio/mpeg",
        length="209715200",
    )
    rss_links.append(new_main)

    rss_after_append = rss_entry.enclosures
    atom_after_append = atom_entry.enclosures
    assert tails(rss_after_append) == [PREVIEW_TAIL, NEW_MAIN_TAIL]
    assert rss_after_append[-1]["length"] == "209715200"
    assert tails(atom_after_append) == [ATOM_PREVIEW_TAIL, ATOM_MAIN_TAIL]

    # The earlier captured outputs are still untouched.
    assert tails(rss_round_1) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(atom_round_1) == [
        ATOM_PREVIEW_TAIL,
        ATOM_MAIN_TAIL,
        RSS_MAIN_TAIL,
    ]


def test_replace_entire_links_list_including_empty():
    entry = parse_fixture(RSS_SAMPLE).entries[0]
    assert tails(entry.enclosures) == [PREVIEW_TAIL, RSS_MAIN_TAIL]

    entry["links"] = []
    assert entry.enclosures == []
    assert entry.enclosures == []
    assert entry.get("enclosures") == []

    entry["links"] = [
        FeedParserDict(rel="alternate", href="https://podcast.example/page"),
        {
            "rel": "enclosure",
            "href": "https://cdn.podcast.example/only.mp3",
            "type": "audio/mpeg",
            "length": "7",
        },
    ]
    enclosures = entry.enclosures
    assert len(enclosures) == 1
    assert isinstance(enclosures[0], FeedParserDict)
    assert enclosures[0] == {
        "href": "https://cdn.podcast.example/only.mp3",
        "type": "audio/mpeg",
        "length": "7",
    }

    entry["links"] = [{"rel": "alternate", "href": "https://podcast.example/a"}]
    assert entry.enclosures == []


def test_enclosures_without_links_keeps_legacy_behavior():
    entry = FeedParserDict()
    assert "enclosures" not in entry
    assert entry.get("enclosures") is None
    with pytest.raises(KeyError):
        entry["enclosures"]
    with pytest.raises(AttributeError):
        entry.enclosures


def test_all_read_ports_share_one_scan(monkeypatch):
    entry = parse_fixture(RSS_SAMPLE).entries[0]
    scan_calls = 0
    original_scan = _scan_enclosure_links

    def counting_scan(links):
        nonlocal scan_calls
        scan_calls += 1
        return original_scan(links)

    monkeypatch.setattr("feedparser.util._scan_enclosure_links", counting_scan)

    assert tails(entry.enclosures) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(entry["enclosures"]) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert tails(entry.get("enclosures")) == [PREVIEW_TAIL, RSS_MAIN_TAIL]
    assert "enclosures" in entry
    assert scan_calls == 1


def test_stable_long_fixture_repeats_do_not_iterate_links():
    entry = parse_fixture(LONG_SAMPLE).entries[0]
    assert len(entry["links"]) == 243
    assert len(entry.enclosures) == 3

    counting_links = CountingLinks(entry["links"])
    entry["links"] = counting_links

    first_read = entry.enclosures
    assert tails(first_read) == [
        "preview-60s.mp3",
        "main-feature.mp3",
        "bonus-extra.mp3",
    ]
    assert counting_links.iterations == 1

    repeated = first_read
    for _ in range(9):
        repeated = entry.enclosures

    # The links sequence is walked exactly once (the initial scan); every
    # later read is served from the cached snapshots with fresh objects.
    assert counting_links.iterations == 1
    assert repeated == first_read
    assert repeated is not first_read


def test_stable_long_fixture_unrelated_link_rel_checks_drop(monkeypatch):
    entry = parse_fixture(LONG_SAMPLE).entries[0]

    original_getitem = FeedParserDict.__getitem__
    rel_values_seen: list[str] = []

    def rel_spy(self, key, _stacklevel=2):
        value = original_getitem(self, key, _stacklevel)
        if key == "rel":
            rel_values_seen.append(value)
        return value

    monkeypatch.setattr(FeedParserDict, "__getitem__", rel_spy)

    scan_calls = 0
    original_scan = _scan_enclosure_links

    def counting_scan(links):
        nonlocal scan_calls
        scan_calls += 1
        return original_scan(links)

    monkeypatch.setattr("feedparser.util._scan_enclosure_links", counting_scan)

    first_read = entry.enclosures

    # The first scan inspects the real ``rel`` of every one of the 243 links:
    # 3 enclosures and 240 unrelated alternate/comments/related links.
    assert scan_calls == 1
    assert len(rel_values_seen) == len(entry["links"]) == 243
    assert sum(rel == "enclosure" for rel in rel_values_seen) == 3
    assert sum(rel != "enclosure" for rel in rel_values_seen) == 240

    rel_values_seen.clear()
    for _ in range(9):
        entry.enclosures

    # On the stable version there are no further scans and no further
    # ``rel`` inspections of unrelated (or any) links.  The old implementation
    # would have performed ten full 243-link scans instead of one.
    assert scan_calls == 1
    assert rel_values_seen == []
    assert tails(first_read) == [
        "preview-60s.mp3",
        "main-feature.mp3",
        "bonus-extra.mp3",
    ]
