import responses, requests, gitlab
from unittest import mock
import gitlab.utils as u

url="http://localhost/api/v4/tests"
calls=[]; sleeps=[]
clock=[0.0]
def fake_sleep(x):
    sleeps.append(x); clock[0]+=x
def cb(req):
    calls.append((clock[0], req.url, req.headers.get("PRIVATE-TOKEN")))
    i=len(calls)
    if i==1: return (429, {"Retry-After":"4"}, b"{}")
    if i==2: return (503, {}, b"{}")
    return (200, {"Link":'<http://localhost/api/v4/tests?page=2>; rel="next"', "X-Page":"1", "X-Next-Page":"2"}, b'[{"id":1}]')

@responses.activate
def main():
    responses.add_callback(responses.GET, url, callback=cb, content_type="application/json")
    with mock.patch.object(u.time,"sleep",side_effect=fake_sleep):
        gl=gitlab.Gitlab("http://localhost", private_token="shared", retry_transient_errors=True)
        r=gl.http_request("get","/tests")
    print("status",r.status_code,"calls",calls,"sleeps",sleeps,"clock",clock[0], "next", r.links.get("next"))
    print("body",r.json())
main()
