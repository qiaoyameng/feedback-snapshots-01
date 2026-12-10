"""Deterministic offline transport used to replay recorded HTTP receipts."""

from __future__ import absolute_import, division, unicode_literals

from dataclasses import dataclass
from typing import Dict


@dataclass
class Response:
    status: int
    body: str
    headers: Dict[str, str]
    fixture_id: str
    source: str = "offline-replay"

    def to_dict(self):
        return {
            "status": self.status,
            "body": self.body,
            "headers": dict(self.headers),
            "fixture_id": self.fixture_id,
            "source": self.source,
        }


class ResponseExhausted(RuntimeError):
    pass


class ReplayTransport:
    """Serve responses in recorded order, one cursor per URL.

    The cursor is persisted in collector state, so reopening a collection
    continues at the next recorded response instead of replaying from zero.
    """

    def __init__(self, routes, cursors=None, source="offline-replay"):
        self.routes = {
            url: list(responses) for url, responses in routes.items()
        }
        self.cursors = dict(cursors or {})
        self.source = source
        self._peek = dict(cursors or {})

    def peek(self, url):
        """Return the next response without consuming it."""
        responses = self.routes.get(url)
        if not responses:
            return Response(
                status=404,
                body="",
                headers={"content-type": "text/html; charset=utf-8"},
                fixture_id="missing-route",
                source=self.source,
            )
        index = self.cursors.get(url, 0)
        if index >= len(responses):
            raise ResponseExhausted(
                "no recorded response left for %s (cursor %s)" % (url, index)
            )
        return responses[index]

    def get(self, url):
        response = self.peek(url)
        self.cursors[url] = self.cursors.get(url, 0) + 1
        return response

    def snapshot(self):
        return dict(self.cursors)


def make_response(fixture_id, status, body, content_type="text/html; charset=utf-8"):
    return Response(
        status=status,
        body=body,
        headers={"content-type": content_type, "x-offline-fixture": fixture_id},
        fixture_id=fixture_id,
    )
