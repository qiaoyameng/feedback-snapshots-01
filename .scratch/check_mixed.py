import responses, gitlab
url="http://localhost/api/v4/tests"
@responses.activate
def main():
    # page1 has Link; page2 empty has ONLY X-Next-Page=3; page3 non-empty
    responses.add(responses.GET,url,json=[{"id":1}],headers={"X-Page":"1","X-Next-Page":"2","Link":'<http://localhost/api/v4/tests?page=2>; rel="next"'},status=200)
    responses.add(responses.GET,url+"?page=2",json=[],headers={"X-Page":"2","X-Next-Page":"3"},status=200)
    responses.add(responses.GET,url+"?page=3",json=[{"id":3}],headers={"X-Page":"3"},status=200)
    lst=gitlab.Gitlab("http://localhost",private_token="t").http_list("/tests",iterator=True)
    print("ids",[x["id"] for x in lst],"calls",[c.request.url for c in responses.calls])
main()
