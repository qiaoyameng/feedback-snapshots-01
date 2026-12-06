from __future__ import annotations

import requests
import responses

import feedparser

ATOM_FEED = (
    b'<feed xmlns="http://www.w3.org/2005/Atom">'
    b"<title>Feed</title></feed>"
)
EMPTY_ATOM_FEED = b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'

OLD_A = "http://127.0.0.1:8097/feed-a-old"
NEW_A = "http://127.0.0.1:8097/feed-a-new"
OLD_B = "http://127.0.0.1:8097/feed-b-old"
MIRROR_B = "http://127.0.0.1:8097/feed-b-mirror"

SHARED_ETAG = '"shared-literal-etag"'
LAST_MODIFIED = "Mon, 03 Apr 2023 01:02:03 GMT"


def _request_headers(request):
    """Return request headers as a case-insensitive mapping."""
    return {key.lower(): value for key, value in request.headers.items()}


def _add_redirect(mock: responses.RequestsMock, url, location, status):
    mock.add(
        responses.GET,
        url,
        status=status,
        headers={"Location": location},
        body=b"",
    )


def _add_feed(
    mock: responses.RequestsMock,
    url,
    body=ATOM_FEED,
    status=200,
    headers=None,
):
    all_headers = {"Content-Type": "application/atom+xml"}
    all_headers.update(headers or {})
    mock.add(
        responses.GET,
        url,
        status=status,
        headers=all_headers,
        body=body,
    )


def _seed(mock: responses.RequestsMock):
    """Both subscriptions start on the same literal ETag."""
    _add_feed(mock, OLD_A, headers={"ETag": SHARED_ETAG})
    _add_feed(mock, OLD_B, headers={"ETag": SHARED_ETAG})


def test_first_fetch_sees_received_headers_and_final_url():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        _seed(mock)

        result_a = feedparser.parse(OLD_A)
        result_b = feedparser.parse(OLD_B)

        assert result_a.status == result_b.status == 200
        assert result_a.etag == result_b.etag == SHARED_ETAG
        assert result_a.href == OLD_A
        assert result_b.href == OLD_B
        assert len(mock.calls) == 2


def test_conditional_headers_only_apply_to_the_saved_address():
    with responses.RequestsMock() as mock:
        _seed(mock)

        result_a = feedparser.parse(
            OLD_A,
            etag=SHARED_ETAG,
            modified=LAST_MODIFIED,
        )
        result_b = feedparser.parse(OLD_B, etag=SHARED_ETAG)

        request_a = _request_headers(mock.calls[0].request)
        request_b = _request_headers(mock.calls[1].request)

    assert request_a["if-none-match"] == SHARED_ETAG
    assert request_a["if-modified-since"] == LAST_MODIFIED
    assert request_b["if-none-match"] == SHARED_ETAG
    assert "if-modified-since" not in request_b

    assert result_a.status == result_b.status == 200
    assert result_a.etag == result_b.etag == SHARED_ETAG


def test_permanent_redirect_does_not_replay_validators_to_new_target():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(
            responses.GET,
            OLD_A,
            status=301,
            headers={"Location": NEW_A},
            body=b"",
        )
        _add_feed(mock, NEW_A, body=EMPTY_ATOM_FEED)

        result = feedparser.parse(OLD_A, etag=SHARED_ETAG)

        first_request = _request_headers(mock.calls[0].request)
        redirected_request = _request_headers(mock.calls[1].request)

    assert first_request["if-none-match"] == SHARED_ETAG
    assert "if-none-match" not in redirected_request
    assert "if-modified-since" not in redirected_request

    assert result.status == 301
    assert result.final_status == 200
    assert result.href == NEW_A
    assert result.redirect_chain[0]["url"] == OLD_A
    assert result.redirect_chain[0]["status"] == 301
    assert result.redirect_chain[1]["url"] == NEW_A
    assert result.redirect_chain[1]["status"] == 200
    assert result.version == "atom10"
    assert result.bozo is False


def test_temporary_redirect_keeps_original_address():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(
            responses.GET,
            OLD_B,
            status=302,
            headers={"Location": MIRROR_B},
            body=b"",
        )
        _add_feed(
            mock,
            MIRROR_B,
            body=EMPTY_ATOM_FEED,
            headers={"ETag": '"mirror"'},
        )

        result = feedparser.parse(OLD_B, etag=SHARED_ETAG)

        redirected_request = _request_headers(mock.calls[1].request)

    assert "if-none-match" not in redirected_request
    assert result.status == 302
    assert result.final_status == 200
    assert result.href == MIRROR_B
    assert result.etag == '"mirror"'
    assert result.href != OLD_B


def test_verified_representation_can_be_replayed_at_its_own_address():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(
            responses.GET,
            OLD_B,
            status=302,
            headers={"Location": MIRROR_B},
            body=b"",
        )
        mock.add(
            responses.GET,
            MIRROR_B,
            status=304,
            headers={"ETag": '"mirror"'},
            body=b"",
        )

        result = feedparser.parse(MIRROR_B, etag='"mirror"')

        request_headers = _request_headers(mock.calls[-1].request)

    assert request_headers["if-none-match"] == '"mirror"'
    assert result.status == 304
    assert result.etag == '"mirror"'
    assert result.feed == {}


def test_conditional_request_can_return_304():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(
            responses.GET,
            OLD_A,
            status=304,
            headers={"ETag": SHARED_ETAG},
            body=b"",
        )

        result = feedparser.parse(OLD_A, etag=SHARED_ETAG)

    assert result.status == 304
    assert result.etag == SHARED_ETAG
    assert result.feed == {}
    assert result.entries == []
    assert result.version == ""
    assert "debug_message" in result
    assert result.bozo is False


def test_conditional_request_can_return_an_empty_but_parseable_feed():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        _add_feed(
            mock,
            OLD_B,
            body=EMPTY_ATOM_FEED,
            headers={"ETag": SHARED_ETAG},
        )

        result = feedparser.parse(OLD_B, etag=SHARED_ETAG)

    assert result.status == 200
    assert result.version == "atom10"
    assert result.entries == []
    assert result.feed == {}
    assert result.bozo is False


def test_304_without_reusable_representation_is_distinguishable():
    with responses.RequestsMock() as mock:
        # No ETag or Last-Modified is returned with the 304.
        mock.add(
            responses.GET,
            OLD_A,
            status=304,
            headers={},
            body=b"",
        )

        result = feedparser.parse(OLD_A, etag=SHARED_ETAG)

    assert result.status == 304
    assert "etag" not in result
    assert "modified" not in result
    assert result.feed == {}
    assert result.entries == []


def test_unconditional_request_stays_unconditional_after_redirect():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(
            responses.GET,
            OLD_A,
            status=301,
            headers={"Location": NEW_A},
            body=b"",
        )
        _add_feed(mock, NEW_A, body=ATOM_FEED)

        result = feedparser.parse(OLD_A)
        request_headers = _request_headers(mock.calls[0].request)

    assert "if-none-match" not in request_headers
    assert "if-modified-since" not in request_headers
    assert result.status == 301
    assert result.href == NEW_A


def test_fetch_failure_is_distinguishable():
    with responses.RequestsMock() as mock:
        mock.add(
            responses.GET,
            OLD_A,
            body=requests.ConnectionError("no route to host"),
        )

        result = feedparser.parse(OLD_A)

    assert result.bozo
    assert isinstance(result.bozo_exception, Exception)
    assert "status" not in result
    assert result.feed == {}
    assert result.entries == []
