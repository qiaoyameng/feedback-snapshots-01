import responses, gitlab

@responses.activate
def main():
    url="http://localhost/api/v4/tests"
    responses.add(responses.GET, url, json=[{"id":1}], headers={"X-Page":"1","X-Next-Page":"2","X-Total":"2","Link":'<http://localhost/api/v4/tests?page=2>; rel="next"'}, status=200)
    responses.add(responses.GET, url+"?page=2", json=[], headers={"X-Page":"2","X-Next-Page":"3","Link":'<http://localhost/api/v4/tests?page=3>; rel="next"'}, status=200)
    responses.add(responses.GET, url+"?page=3", json=[{"id":3}], headers={"X-Page":"3","X-Next-Page":""}, status=200)
    lst=gitlab.Gitlab("http://localhost", private_token="t").http_list("/tests", iterator=True)
    print("pages seen", [x["id"] for x in lst], "calls", len(responses.calls))
    print("next_url after", lst._next_url)
main()
