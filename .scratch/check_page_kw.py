import responses, gitlab
url="http://localhost/api/v4/tests"
@responses.activate
def main():
    responses.add(responses.GET, url+"?page=3", json=[{"id":3}], headers={"X-Page":"3"}, status=200, match=[responses.matchers.query_param_matcher({"page":"3"})])
    gl=gitlab.Gitlab("http://localhost",private_token="t")
    import warnings
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        lst=gl.http_list("/tests", iterator=True, page=3)
        print("warnings", [str(x.message) for x in w])
        print("ids", [x["id"] for x in lst], "urls", [c.request.url for c in responses.calls])
main()
