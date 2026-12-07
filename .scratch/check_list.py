import responses, gitlab
url="http://localhost/api/v4/tests"

@responses.activate
def with_link():
    responses.add(responses.GET, url, json=[{"id":1}], headers={"X-Page":"1","X-Next-Page":"2","Link":'<http://localhost/api/v4/tests?page=2>; rel="next"'}, status=200)
    responses.add(responses.GET, url+"?page=2", json=[], headers={"X-Page":"2","X-Next-Page":"3","Link":'<http://localhost/api/v4/tests?page=3>; rel="next"'}, status=200)
    responses.add(responses.GET, url+"?page=3", json=[{"id":3}], headers={"X-Page":"3"}, status=200)
    lst=gitlab.Gitlab("http://localhost", private_token="t").http_list("/tests", iterator=True)
    print("LINK: ids", [x["id"] for x in lst], "wire calls", len(responses.calls), "urls", [c.request.url for c in responses.calls])

@responses.activate
def header_only():
    responses.add(responses.GET, url, json=[{"id":1}], headers={"X-Page":"1","X-Next-Page":"2"}, status=200)
    responses.add(responses.GET, url+"?page=2", json=[], headers={"X-Page":"2","X-Next-Page":"3"}, status=200)
    responses.add(responses.GET, url+"?page=3", json=[{"id":3}], headers={"X-Page":"3"}, status=200)
    lst=gitlab.Gitlab("http://localhost", private_token="t").http_list("/tests", iterator=True)
    print("HEADER-ONLY: ids", [x["id"] for x in lst], "wire calls", len(responses.calls), "urls", [c.request.url for c in responses.calls])

with_link(); header_only()
