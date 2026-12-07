import responses, gitlab
from unittest import mock
import gitlab.utils as u
url="http://localhost/api/v4/tests"
sleeps=[]; clock=[0.0]; calls=[]
def fs(x): sleeps.append((clock[0],x)); clock[0]+=x
def cb(req):
    calls.append((clock[0],req.url))
    n=len(calls)
    if n==1: return (429,{"Retry-After":"4"},b"")
    if n==2: return (503,{},b"")
    return (200,{"X-Page":"1","X-Next-Page":"2"},b'[{"id":"a1"}]')
@responses.activate
def main():
    responses.add_callback(responses.GET,url,callback=cb,content_type="application/json")
    with mock.patch.object(u.time,"sleep",side_effect=fs):
        gl=gitlab.Gitlab("http://localhost",private_token="shared",retry_transient_errors=True)
        r=gl.http_request("get","/tests")
    print("calls",calls); print("sleeps",sleeps); print("got page ids",r.json())
main()
