"""Record what stock python-gitlab does at both entry points."""

import responses
from unittest import mock
import gitlab
from gitlab import utils

URL = "http://localhost/api/v4/tests"

def list_with_header_only_successor():
    @responses.activate
    def run():
        responses.add(responses.GET, URL, json=[{"id": 1}], status=200,
                      headers={"X-Page": "1", "X-Next-Page": "2"})
        responses.add(responses.GET, URL + "?page=2", json=[], status=200,
                      headers={"X-Page": "2", "X-Next-Page": "3"})
        responses.add(responses.GET, URL + "?page=3", json=[{"id": 3}], status=200,
                      headers={"X-Page": "3", "X-Next-Page": ""})
        gl = gitlab.Gitlab("http://localhost", private_token="shared")
        items = list(gl.http_list("/tests", iterator=True))
        return [i["id"] for i in items], [c.request.url for c in responses.calls]
    return run()

def list_with_link_on_empty_page():
    @responses.activate
    def run():
        responses.add(responses.GET, URL, json=[{"id": 1}], status=200,
                      headers={"X-Page": "1", "X-Next-Page": "2",
                               "Link": '<' + URL + '?page=2>; rel="next"'})
        responses.add(responses.GET, URL + "?page=2", json=[], status=200,
                      headers={"X-Page": "2", "X-Next-Page": "3",
                               "Link": '<' + URL + '?page=3>; rel="next"'})
        responses.add(responses.GET, URL + "?page=3", json=[{"id": 3}], status=200,
                      headers={"X-Page": "3", "X-Next-Page": ""})
        gl = gitlab.Gitlab("http://localhost", private_token="shared")
        items = list(gl.http_list("/tests", iterator=True))
        return [i["id"] for i in items], [c.request.url for c in responses.calls]
    return run()

def retry_timeline(transient_retry: bool):
    clock = [0.0]
    sleeps = []
    calls = []

    def fake_sleep(seconds):
        sleeps.append((clock[0], seconds))
        clock[0] += seconds

    def callback(request):
        calls.append((clock[0], request.url))
        n = len(calls)
        if n == 1:
            return (429, {"Retry-After": "4"}, b"{}")
        if n == 2:
            return (503, {}, b"{}")
        return (200, {"X-Page": "1", "X-Next-Page": "2"}, b'[{"a1": 1}]')

    @responses.activate
    def run():
        responses.add_callback(responses.GET, URL, callback=callback,
                               content_type="application/json")
        with mock.patch.object(utils.time, "sleep", fake_sleep):
            gl = gitlab.Gitlab("http://localhost", private_token="shared",
                               retry_transient_errors=transient_retry)
            try:
                response = gl.http_request("get", "/tests")
                return ("200", response.status_code, calls, sleeps)
            except gitlab.GitlabHttpError as exc:
                return ("raise", exc.response_code, calls, sleeps)
    return run()


if __name__ == "__main__":
    print("empty page + X-Next-Page only ->", list_with_header_only_successor())
    print("empty page + Link and X-Next-Page ->", list_with_link_on_empty_page())
    print("429 -> 503, default transient policy ->", retry_timeline(False))
    print("429 -> 503, retry_transient_errors=True ->", retry_timeline(True))
