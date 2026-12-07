import argparse
from gitlab import utils
from unittest import mock

p=argparse.ArgumentParser()
p.add_argument("--max-retries", type=int, default=10)
p.add_argument("--transient", action="store_true")
a=p.parse_args()
sleeps=[]
def fs(x): sleeps.append(x)
utils.time.sleep=fs
r=utils.Retry(max_retries=a.max_retries, retry_transient_errors=a.transient)
for code,headers in [(429,{"Retry-After":"4"}), (503,{})]:
    print(code, "retry=", r.handle_retry_on_status(code,headers), "cur=",r.cur_retries,"sleeps=",sleeps)
print("503 with Retry-After:", r.handle_retry_on_status(503, {"Retry-After":"4"}))
