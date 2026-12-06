"""End-to-end fetch provenance regressions for the two supplier mirrors.

Every test drives the real ``feedparser.parse()`` URL entry point. All HTTP
traffic is intercepted on loopback URLs by the ``responses`` library, so the
fixture bytes registered below are the exact bytes ``requests`` sends and that
feedparser consumes. No external host is ever contacted.

The regressions trace one attribution from the live HTTP request, the response
language and the final address down to the native feedparser author layers
(``author``, ``author_detail``, ``authors``, ``contributors`` and the Atom
``source`` layer), including same-name authors that differ only by contact.
"""

from __future__ import annotations

import pathlib
import xml.sax

import pytest
import requests
import responses

import feedparser

FIXTURE_DIR = pathlib.Path(__file__).parent / "fixtures" / "provenance"
LOOPBACK = "http://127.0.0.1:8097"

# Supplier A: a temporary redirect followed by an Atom 1.0 response.
A_ENTRY_URL = f"{LOOPBACK}/supplier/a"
A_FINAL_URL = f"{LOOPBACK}/mirrors/a/atom.xml"
A_ALT_ENTRY_URL = f"{LOOPBACK}/supplier/a-redirected"
A_ALT_FINAL_URL = f"{LOOPBACK}/mirrors/a/other/atom.xml"

# Supplier B: direct RSS 2.0 responses, including a same-name late reply.
B_ENTRY_URL = f"{LOOPBACK}/supplier/b"
B_LATE_URL = f"{LOOPBACK}/supplier/b/late"

# Additional fetch outcomes.
EMPTY_URL = f"{LOOPBACK}/supplier/empty"
ZERO_BYTES_URL = f"{LOOPBACK}/supplier/zero-bytes"
LOOSE_URL = f"{LOOPBACK}/supplier/loose"
CHANNEL_DIFF_URL = f"{LOOPBACK}/mirrors/a/atom-channel-author.xml"
ENTRY_DIFF_URL = f"{LOOPBACK}/mirrors/a/atom-entry-author.xml"

ATOM_TYPE = "application/atom+xml"
RSS_TYPE = "application/rss+xml"

# Hand-written expectations derived directly from the XML declarations.
# They intentionally live apart from any parsed dictionary.
ATOM_FEED_AUTHOR = "Mirror A Channel (channel@mirror-a.org)"
ATOM_FEED_AUTHOR_DETAIL = {
    "name": "Mirror A Channel",
    "email": "channel@mirror-a.org",
}
ATOM_ENTRY_AUTHOR = "Sam Doe (sam@mirror-a.org)"
ATOM_ENTRY_AUTHOR_DETAIL = {
    "name": "Sam Doe",
    "email": "sam@mirror-a.org",
    "href": "http://mirror-a.org/about/sam",
}
ATOM_CONTRIBUTORS = [
    {"name": "Jamie Roe", "email": "jamie@mirror-a.org"},
    {"name": "Jamie Roe", "email": "jamie@partner.net"},
]
ATOM_SOURCE_AUTHOR = "Source Desk (desk@origin.org)"
ATOM_SOURCE_AUTHOR_DETAIL = {
    "name": "Source Desk",
    "email": "desk@origin.org",
}

ATOM_CHANNEL_RENAMED_DETAIL = {
    "name": "Mirror A Channel Renamed",
    "email": "channel-renamed@mirror-a.org",
}
ATOM_ENTRY_REASSIGNED_DETAIL = {
    "name": "Sam Doe",
    "email": "sam@reassigned.org",
    "href": "http://mirror-a.org/about/sam",
}

RSS_CHANNEL_AUTHOR_DETAIL = {
    "name": "Mirror B Channel",
    "email": "channel@mirror-b.org",
}


def _fixture(name: str) -> bytes:
    return (FIXTURE_DIR / name).read_bytes()


def _register_body(
    mock: responses.RequestsMock,
    url: str,
    body: bytes,
    *,
    content_type: str,
    language: str | None = None,
) -> None:
    headers = {"Content-Language": language} if language else {}
    mock.get(url, body=body, content_type=content_type, headers=headers)


def _register_redirect(
    mock: responses.RequestsMock, entry_url: str, target_url: str
) -> None:
    mock.get(entry_url, status=307, headers={"Location": target_url})


def _register_supplier_topology(mock: responses.RequestsMock) -> None:
    atom_a = _fixture("mirror_a_atom.xml")
    rss_b = _fixture("mirror_b_rss.xml")
    rss_b_late = _fixture("mirror_b_rss_late.xml")

    _register_redirect(mock, A_ENTRY_URL, A_FINAL_URL)
    _register_redirect(mock, A_ALT_ENTRY_URL, A_ALT_FINAL_URL)
    _register_body(mock, A_FINAL_URL, atom_a, content_type=ATOM_TYPE, language="en-US")
    _register_body(
        mock, A_ALT_FINAL_URL, atom_a, content_type=ATOM_TYPE, language="en-US"
    )

    _register_body(mock, B_ENTRY_URL, rss_b, content_type=RSS_TYPE, language="en-GB")
    _register_body(
        mock, B_LATE_URL, rss_b_late, content_type=RSS_TYPE, language="en-GB"
    )

    _register_body(
        mock,
        EMPTY_URL,
        _fixture("empty_feed.xml"),
        content_type=ATOM_TYPE,
        language="en-US",
    )
    _register_body(mock, ZERO_BYTES_URL, b"", content_type=ATOM_TYPE)
    _register_body(
        mock,
        LOOSE_URL,
        _fixture("loose_reply.xml"),
        content_type=ATOM_TYPE,
        language="en-US",
    )
    _register_body(
        mock,
        CHANNEL_DIFF_URL,
        _fixture("mirror_a_atom_channel_author.xml"),
        content_type=ATOM_TYPE,
        language="en-US",
    )
    _register_body(
        mock,
        ENTRY_DIFF_URL,
        _fixture("mirror_a_atom_entry_author.xml"),
        content_type=ATOM_TYPE,
        language="en-US",
    )


def classify_receipt(result: feedparser.FeedParserDict) -> str:
    """Collapse a fetch result into the three archive receipt buckets."""

    if result.get("version") and not result.bozo:
        return "content" if result.entries else "legal_empty"
    return "incomplete"


@pytest.fixture
def server() -> responses.RequestsMock:
    # A nested mock keeps every registration scoped to one test, even though
    # conftest.py starts a session-wide responses mock for the XML suite.
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        _register_supplier_topology(mock)
        yield mock


def _assert_atom_author_layers(result: feedparser.FeedParserDict) -> None:
    feed = result.feed
    entry = result.entries[0]

    assert feed["author"] == ATOM_FEED_AUTHOR
    assert dict(feed["author_detail"]) == ATOM_FEED_AUTHOR_DETAIL
    assert [dict(item) for item in feed["authors"]] == [ATOM_FEED_AUTHOR_DETAIL]

    assert entry["author"] == ATOM_ENTRY_AUTHOR
    assert dict(entry["author_detail"]) == ATOM_ENTRY_AUTHOR_DETAIL
    assert [dict(item) for item in entry["authors"]] == [ATOM_ENTRY_AUTHOR_DETAIL]

    # Two contributors share a display name; both contacts must survive.
    assert [dict(item) for item in entry["contributors"]] == ATOM_CONTRIBUTORS
    assert len(entry["contributors"]) == 2

    source = entry["source"]
    assert source["author"] == ATOM_SOURCE_AUTHOR
    assert dict(source["author_detail"]) == ATOM_SOURCE_AUTHOR_DETAIL
    assert [dict(item) for item in source["authors"]] == [
        ATOM_SOURCE_AUTHOR_DETAIL
    ]

    # The channel identity must never be promoted to the explicit entry author.
    assert entry["author_detail"] != feed["author_detail"]
    assert source["author_detail"] != entry["author_detail"]


def test_supplier_a_redirect_atom_keeps_full_provenance(
    server: responses.RequestsMock,
) -> None:
    result = feedparser.parse(A_ENTRY_URL)

    # A real request hit the entry URL, followed the 307 and consumed the
    # final Atom bytes from the redirect target.
    assert result["status"] == 200
    assert result["href"] == A_FINAL_URL
    assert result["bozo"] is False
    assert result["version"] == "atom10"
    assert [call.request.url for call in server.calls] == [
        A_ENTRY_URL,
        A_FINAL_URL,
    ]
    assert server.calls[0].response.status_code == 307
    assert server.calls[1].response.content == _fixture("mirror_a_atom.xml")
    assert feedparser.http.ACCEPT_HEADER in server.calls[0].request.headers["Accept"]

    # Response language and absolute resolution against the final address.
    assert result.feed["language"] == "en-US"
    entry = result.entries[0]
    assert entry["link"] == f"{LOOPBACK}/mirrors/a/post/1"
    assert entry["links"][0]["href"] == entry["link"]
    assert entry["content"][0]["base"] == A_FINAL_URL
    assert entry["content"][0]["language"] == "fr"
    assert entry["content"][0]["value"] == "Bonjour le monde"

    _assert_atom_author_layers(result)
    assert classify_receipt(result) == "content"


def test_supplier_b_rss_distinguishes_same_name_late_response(
    server: responses.RequestsMock,
) -> None:
    normal = feedparser.parse(B_ENTRY_URL)
    late = feedparser.parse(B_LATE_URL)

    assert normal["status"] == late["status"] == 200
    assert normal["version"] == late["version"] == "rss20"
    assert normal.feed["language"] == late.feed["language"] == "en-GB"

    # Each parsed response keeps its own request, final address and raw bytes.
    assert [call.request.url for call in server.calls] == [B_ENTRY_URL, B_LATE_URL]
    assert server.calls[0].response.content == _fixture("mirror_b_rss.xml")
    assert server.calls[1].response.content == _fixture("mirror_b_rss_late.xml")

    # Independent channel signature versus explicit item author.
    assert dict(normal.feed["author_detail"]) == RSS_CHANNEL_AUTHOR_DETAIL
    normal_entry = normal.entries[0]
    assert normal_entry["author_detail"]["name"] == "Sam Doe"
    assert normal_entry["author_detail"]["email"] == "sam@mirror-b.org"
    assert normal_entry.get("contributors") is None

    # Same display name and line count, but the late contact must win for the
    # late response instead of being confused with the earlier one.
    late_entry = late.entries[0]
    assert late_entry["author_detail"]["name"] == "Sam Doe"
    assert late_entry["author_detail"]["email"] == "sam@late-b.org"
    assert (
        late_entry["author_detail"]["email"]
        != normal_entry["author_detail"]["email"]
    )
    assert late["href"] == B_LATE_URL
    assert normal["href"] == B_ENTRY_URL
    assert classify_receipt(normal) == classify_receipt(late) == "content"


@pytest.mark.parametrize("order", ["a-first", "b-first"])
def test_mirror_order_does_not_change_provenance(
    server: responses.RequestsMock, order: str
) -> None:
    urls = [A_ENTRY_URL, B_ENTRY_URL]
    if order == "b-first":
        urls.reverse()

    results = {url: feedparser.parse(url) for url in urls}
    atom = results[A_ENTRY_URL]
    rss = results[B_ENTRY_URL]

    assert atom["href"] == A_FINAL_URL
    assert rss["href"] == B_ENTRY_URL
    assert atom.entries[0]["author_detail"]["email"] == "sam@mirror-a.org"
    assert rss.entries[0]["author_detail"]["email"] == "sam@mirror-b.org"
    requested_entry_urls = [
        call.request.url for call in server.calls if call.request.url in urls
    ]
    assert requested_entry_urls == urls


def test_receipt_separates_legal_empty_incomplete_and_content(
    server: responses.RequestsMock,
) -> None:
    content = feedparser.parse(A_ENTRY_URL)
    legal_empty = feedparser.parse(EMPTY_URL)
    zero_bytes = feedparser.parse(ZERO_BYTES_URL)
    loose = feedparser.parse(LOOSE_URL)

    assert classify_receipt(content) == "content"
    assert classify_receipt(legal_empty) == "legal_empty"
    assert classify_receipt(zero_bytes) == "incomplete"
    assert classify_receipt(loose) == "incomplete"

    # The legal empty feed is a complete parse with no entries.
    assert legal_empty["bozo"] is False
    assert legal_empty["version"] == "atom10"
    assert legal_empty.entries == []
    assert legal_empty.feed["language"] == "en-US"
    assert legal_empty["status"] == 200

    # A zero-byte response keeps the ordinary HTTP receipt but parses nothing.
    assert zero_bytes["status"] == 200
    assert zero_bytes["href"] == ZERO_BYTES_URL
    assert zero_bytes["headers"]["content-type"] == ATOM_TYPE
    assert zero_bytes.entries == []
    assert "version" not in zero_bytes

    # The ill-formed reply fails strict parsing and is flagged incomplete.
    assert loose["bozo"] == 1
    assert isinstance(loose["bozo_exception"], xml.sax.SAXParseException)
    assert loose.entries[0]["author_detail"]["name"] == "Sam Doe"


def test_forced_loose_parser_recovers_the_ill_formed_reply(
    server: responses.RequestsMock, use_loose_parser: None
) -> None:
    result = feedparser.parse(LOOSE_URL)

    assert result["bozo"] is False
    assert result["version"] == "atom10"
    assert result.feed["language"] == "en-US"
    entry = result.entries[0]
    assert entry["author_detail"] == {"name": "Sam Doe", "email": "sam@loose.org"}
    assert entry["link"] == f"{LOOPBACK}/loose/post/1"
    assert entry["content"][0]["base"] == LOOSE_URL


def test_redirect_only_diff_changes_address_not_author_layers(
    server: responses.RequestsMock,
) -> None:
    original = feedparser.parse(A_ENTRY_URL)
    redirected = feedparser.parse(A_ALT_ENTRY_URL)

    assert redirected["href"] == A_ALT_FINAL_URL
    assert original["href"] != redirected["href"]
    assert redirected.entries[0]["link"] == f"{LOOPBACK}/mirrors/a/other/post/1"
    assert redirected.entries[0]["content"][0]["base"] == A_ALT_FINAL_URL

    # Only the mirror jump differs; the served bytes and author layers stay
    # identical, while addresses rebase onto the new final location.
    assert original.feed["author_detail"] == redirected.feed["author_detail"]
    assert original.feed["authors"] == redirected.feed["authors"]
    left = original.entries[0]
    right = redirected.entries[0]
    assert left["author_detail"] == right["author_detail"]
    assert left["authors"] == right["authors"]
    assert left["contributors"] == right["contributors"]
    assert left["source"]["author_detail"] == right["source"]["author_detail"]


def test_channel_author_only_diff_leaves_entry_layers_intact(
    server: responses.RequestsMock,
) -> None:
    original = feedparser.parse(A_FINAL_URL)
    variant = feedparser.parse(CHANNEL_DIFF_URL)

    # Only the outer default author changes.
    assert dict(original.feed["author_detail"]) == ATOM_FEED_AUTHOR_DETAIL
    assert dict(variant.feed["author_detail"]) == ATOM_CHANNEL_RENAMED_DETAIL

    original_entry = original.entries[0]
    variant_entry = variant.entries[0]
    assert variant_entry["author_detail"] == original_entry["author_detail"]
    assert variant_entry["authors"] == original_entry["authors"]
    assert variant_entry["contributors"] == original_entry["contributors"]
    assert (
        variant_entry["source"]["author_detail"]
        == original_entry["source"]["author_detail"]
    )
    assert variant_entry["author_detail"] != variant.feed["author_detail"]


def test_entry_author_only_diff_leaves_channel_and_source_intact(
    server: responses.RequestsMock,
) -> None:
    original = feedparser.parse(A_FINAL_URL)
    variant = feedparser.parse(ENTRY_DIFF_URL)

    assert variant.feed["author_detail"] == original.feed["author_detail"]
    assert (
        variant.entries[0]["source"]["author_detail"]
        == original.entries[0]["source"]["author_detail"]
    )
    assert variant.entries[0]["contributors"] == original.entries[0]["contributors"]

    assert dict(original.entries[0]["author_detail"]) == ATOM_ENTRY_AUTHOR_DETAIL
    assert dict(variant.entries[0]["author_detail"]) == ATOM_ENTRY_REASSIGNED_DETAIL
    assert variant.entries[0]["author"] == "Sam Doe (sam@reassigned.org)"


def test_rss_fixtures_differ_only_by_contact() -> None:
    normal = _fixture("mirror_b_rss.xml").decode("utf-8")
    late = _fixture("mirror_b_rss_late.xml").decode("utf-8")

    assert len(normal.splitlines()) == len(late.splitlines())
    assert normal.count("Sam Doe") == late.count("Sam Doe") == 1
    assert "sam@mirror-b.org" in normal
    assert "sam@late-b.org" in late
    assert normal.replace("sam@mirror-b.org", "sam@late-b.org") == late


def test_unregistered_loopback_url_is_not_fetched(
    server: responses.RequestsMock,
) -> None:
    # The mock rejects unknown routes instead of touching the network; the
    # fetch layer records that as a bozo result without raising.
    result = feedparser.parse(f"{LOOPBACK}/supplier/does-not-exist")
    assert result["bozo"] is True
    assert isinstance(result["bozo_exception"], requests.exceptions.ConnectionError)
    assert result.entries == []
