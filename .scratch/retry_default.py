import responses, gitlab
url="http://localhost/api/v4/tests"
@responses.activate
def main():
    responses.add(responses.GET,url,status=503,json={})
    gl=gitlab.Gitlab("http://localhost",private_token="shared")
    try:
        gl.http_request("get","/tests")
    except Exception as e:
        print(type(e).__name__, getattr(e,"response_code",None), "calls", len(responses.calls))
main()
