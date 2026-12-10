"""The recorded A/B/C scenario used by the CLI and the test suite."""

from __future__ import absolute_import, division, unicode_literals

from .transport import ReplayTransport, make_response


A_HOME_BODY = (
    '<!doctype html><table><a href="/b/2">说明</a>'
    '<tr><td>A</td></tr></table>'
    '<a data-book="A" href="/a/2">续页</a>'
)

A_CONTINUATION_BODY = (
    '<!doctype html>\n'
    '<section data-book="A" data-page="2" data-total="2" '
    'data-signature="39aa34f7f9f87decc15958a2f58b647017adb658f411c85064b1cb8fed473c03">\n'
    '<item data-id="A-2-1" '
    'data-signature="06da10efc99c6832d197441040ef0c0cb29d6abd6ffbb0edbcdb28d7f7344607">'
    '甲件</item>\n'
    '<item data-id="A-2-2" '
    'data-signature="b5be47511575220685efa7ce244f0d034aa4e224b2b4cf73d7847ef82107cd92">'
    '乙件</item>\n'
    '</section>'
)

B_HOME_BODY = '<!doctype html><a data-book="B" href="/b/2">续页</a>'

B_PLACEHOLDER_BODY = '<title>制单中</title>'

B_EMPTY_PART_BODY = (
    '<!doctype html><section data-book="B" data-page="2" data-total="0"></section>'
)

C_HOME_BODY = '<!doctype html><a data-book="C" href="/c/2">续页</a>'

C_MISCOVERED_BODY = (
    '<!doctype html><section data-book="B" data-page="2" data-total="0"></section>'
)

REGISTRY = {
    "A": {"page": 2, "home": "/a/"},
    "B": {"page": 2, "home": "/b/"},
    "C": {"page": 2, "home": "/c/"},
}

EXPECTED_PAGES = {"A": "/a/2", "B": "/b/2", "C": "/c/2"}


def routes():
    return {
        "/a/": [make_response("home-a-1", 200, A_HOME_BODY)],
        "/b/": [make_response("home-b-1", 200, B_HOME_BODY)],
        "/c/": [make_response("home-c-1", 200, C_HOME_BODY)],
        "/a/2": [make_response("a-cont-1", 200, A_CONTINUATION_BODY)],
        "/b/2": [
            make_response("b-cont-1", 200, B_PLACEHOLDER_BODY),
            make_response("b-cont-2", 200, B_EMPTY_PART_BODY),
        ],
        "/c/2": [make_response("c-cont-1", 200, C_MISCOVERED_BODY)],
    }


def build_transport(cursors=None):
    return ReplayTransport(routes(), cursors=cursors)
