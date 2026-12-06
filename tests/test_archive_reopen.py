import io

import pytest
import responses

import feedparser

XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="en" xml:base="articles/">
  <title>Multilingual</title>
  <entry xml:base="v2/" xml:lang="en">
    <title>Entry</title>
    <summary type="html">&lt;p&gt;Hallo &lt;img src="bild.png"/&gt;&lt;a href="mehr.html"&gt;mehr&lt;/a&gt;&lt;/p&gt;</summary>
    <content type="html" xml:lang="de" xml:base="https://de.example/artikel/">&lt;p&gt;Hallo &lt;img src="bild.png"/&gt;&lt;a href="mehr.html"&gt;mehr&lt;/a&gt;&lt;/p&gt;</content>
    <content type="html" xml:lang="de">&lt;p&gt;Hallo &lt;img src="bild.png"/&gt;&lt;a href="mehr.html"&gt;mehr&lt;/a&gt;&lt;/p&gt;</content>
    <source xml:lang="fr" xml:base="https://fr.example/">
      <title>Quelle</title>
      <content type="html">&lt;a href="suite.html"&gt;suite&lt;/a&gt;</content>
    </source>
    <content type="image/png" src="bild.png"/>
    <content type="image/png" src="https://static.example/fixed.png"/>
  </entry>
</feed>
"""

HEADERS = {
    "content-type": "application/atom+xml",
    "content-location": "news/feed.atom",
    "content-language": "de",
}

ORIGIN_URL = "http://127.0.0.1:8097/feed"


@pytest.fixture
def archive():
    with responses.RequestsMock() as mocked:
        mocked.get(
            ORIGIN_URL,
            body=XML.encode("utf-8"),
            headers={
                "Content-Type": "application/atom+xml",
                "Content-Location": "news/feed.atom",
                "Content-Language": "de",
            },
        )
        return feedparser.parse(ORIGIN_URL)


def test_bytes_entry_matches_local_http(archive):
    from_bytes = feedparser.parse(
        io.BytesIO(XML.encode("utf-8")),
        response_headers=HEADERS,
        response_url=ORIGIN_URL,
    )

    assert from_bytes["href"] == archive["href"]
    assert from_bytes.entries[0].content == archive.entries[0].content
    assert from_bytes.entries[0].summary_detail == archive.entries[0].summary_detail


def test_content_roles_and_languages(archive):
    entry = archive.entries[0]
    absolute, inherited = entry.content[0], entry.content[1]

    assert absolute["language"] == "de"
    assert absolute["base"] == "https://de.example/artikel/"
    assert absolute["base_literal"] == "https://de.example/artikel/"
    assert absolute["base_declarations"] == [
        "articles/",
        "v2/",
        "https://de.example/artikel/",
    ]
    assert inherited["language"] == "de"
    assert inherited["base"] == ORIGIN_URL.rsplit("/", 1)[0] + "/news/articles/v2/"

    assert absolute.get("src") is None
    assert inherited.get("src") is None


def test_external_content_src_resolves(archive):
    external, fixed = archive.entries[0].content[2:4]
    assert external["src"] == ORIGIN_URL.rsplit("/", 1)[0] + (
        "/news/articles/v2/bild.png"
    )
    assert external["src_literal"] == "bild.png"
    assert external["src_source"] == "resolved"

    assert fixed["src"] == "https://static.example/fixed.png"
    assert fixed["src_source"] == "absolute"


def test_source_scope_restores_language_and_base(archive):
    entry = archive.entries[0]
    source = entry.source

    assert source.title_detail["language"] == "fr"
    assert source.title_detail["base"] == "https://fr.example/"
    assert source.content_detail["language"] == "fr"
    assert source.content_detail["base"] == "https://fr.example/"

    for item in entry.content:
        expected = "de" if item is entry.content[0] or item is entry.content[1] else "en"
        assert item["language"] == expected
        assert item["base"] != "https://fr.example/"


def test_reopen_only_changes_response_dependent_references(archive):
    reopened = feedparser.reopen(
        archive,
        response_headers={"content-location": "feed.atom"},
        response_url="https://cdn.example/archive/",
    )

    assert reopened["base"] == "https://cdn.example/archive/feed.atom"
    entry = reopened.entries[0]

    assert entry.summary_detail["value"] == (
        '<p>Hallo <img src="https://cdn.example/archive/articles/v2/bild.png" />'
        '<a href="https://cdn.example/archive/articles/v2/mehr.html">mehr</a></p>'
    )
    absolute, inherited = entry.content[0], entry.content[1]
    assert absolute["value"] == (
        '<p>Hallo <img src="https://de.example/artikel/bild.png" />'
        '<a href="https://de.example/artikel/mehr.html">mehr</a></p>'
    )
    assert inherited["value"] == (
        '<p>Hallo <img src="https://cdn.example/archive/articles/v2/bild.png" />'
        '<a href="https://cdn.example/archive/articles/v2/mehr.html">mehr</a></p>'
    )
    assert entry.content[2]["src"] == "https://cdn.example/archive/articles/v2/bild.png"
    assert entry.content[3]["src"] == "https://static.example/fixed.png"


def test_reopen_sequence_keeps_evidence_and_summaries(archive):
    relocated = feedparser.reopen(
        archive,
        response_headers={"content-location": "feed.atom"},
        response_url="https://cdn.example/archive/",
    )
    restored = feedparser.reopen(
        relocated, response_headers=HEADERS, response_url=ORIGIN_URL
    )

    assert restored["base"] == ORIGIN_URL.rsplit("/", 1)[0] + "/news/feed.atom"
    assert restored.entries[0].summary == archive.entries[0].summary
    assert restored.entries[0].summary_detail == archive.entries[0].summary_detail
    assert restored.entries[0].content[0]["base_declarations"] == [
        "articles/",
        "v2/",
        "https://de.example/artikel/",
    ]
    assert restored.entries[0].content[3]["src"] == "https://static.example/fixed.png"


def test_reopen_disabled_resolution_reads_literals():
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom" xml:base="articles/">'
        "<entry><title>t</title>"
        '<content type="html">&lt;img src="bild.png"/&gt;</content>'
        '<content type="image/png" src="bild.png"/>'
        "</entry></feed>"
    )
    parsed = feedparser.parse(
        io.BytesIO(xml.encode("utf-8")),
        response_headers={"content-location": "https://example.test/feed.atom"},
        resolve_relative_uris=False,
    )

    assert parsed.entries[0].content[0]["value"] == '<img src="bild.png" />'
    assert parsed.entries[0].content[1]["src"] == "bild.png"
    assert parsed.entries[0].content[1]["src_source"] == "literal"

    reopened = feedparser.reopen(parsed)
    assert reopened.entries[0].content[0]["value"] == '<img src="bild.png" />'
    assert reopened.entries[0].content[1]["src"] == "bild.png"


def test_missing_base_keeps_pending_state():
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<entry><title>t</title>"
        '<content type="html">&lt;img src="bild.png"/&gt;</content>'
        '<content type="image/png" src="bild.png"/>'
        "</entry></feed>"
    )
    parsed = feedparser.parse(
        io.BytesIO(xml.encode("utf-8")),
        response_headers={"content-type": "application/atom+xml"},
    )

    content = parsed.entries[0].content
    assert content[0]["base_pending"] is True
    assert content[0]["value"] == '<img src="bild.png" />'
    assert content[1]["src"] == "bild.png"
    assert content[1]["src_pending"] is True
    assert content[1]["src_source"] == "pending"

    reopened = feedparser.reopen(
        parsed, response_headers={"content-location": "https://cdn.test/feed.atom"}
    )
    assert reopened.entries[0].content[0]["value"] == (
        '<img src="https://cdn.test/bild.png" />'
    )
    assert reopened.entries[0].content[1]["src"] == "https://cdn.test/bild.png"


def test_reopen_does_not_modify_original(archive):
    before = archive.entries[0].content[2]["src"]
    feedparser.reopen(
        archive,
        response_headers={"content-location": "feed.atom"},
        response_url="https://cdn.example/archive/",
    )
    assert archive.entries[0].content[2]["src"] == before


def test_entry_link_follows_response_rebinding():
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        '<entry><title>t</title><link rel="alternate" href="page.html"/>'
        "</entry></feed>"
    )
    parsed = feedparser.parse(
        io.BytesIO(xml.encode("utf-8")),
        response_headers={"content-location": "news/feed.atom"},
        response_url="https://origin.test/base/feed.atom",
    )
    href = "https://origin.test/base/news/page.html"
    assert parsed.entries[0]["link"] == href
    assert parsed.entries[0].links[0]["href"] == href

    reopened = feedparser.reopen(
        parsed,
        response_url="https://cdn.test/x/",
        response_headers={"content-location": "feed.atom"},
    )
    assert reopened.entries[0]["link"] == "https://cdn.test/x/page.html"
    assert reopened.entries[0].links[0]["href"] == "https://cdn.test/x/page.html"
