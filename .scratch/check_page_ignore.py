import responses, gitlab, warnings
url="http://localhost/api/v4/tests"
@responses.activate
def main():
    responses.add(responses.GET,url,json=[{"id":1}],status=200, match=[responses.matchers.query_param_matcher({})])
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        lst=gitlab.Gitlab("http://localhost",private_token="t").http_list("/tests",iterator=True,page=3)
    print("warn", bool(w), "ids",[x["id"] for x in lst],"urls",[c.request.url for c in responses.calls])
main()
