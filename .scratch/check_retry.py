from unittest import mock
from gitlab import utils

sleeps=[]
orig=utils.time.sleep
def fake_sleep(x):
    sleeps.append(x)
utils.time.sleep=fake_sleep

r=utils.Retry(max_retries=10, retry_transient_errors=True)
t=["t=0 429 Retry-After=4", "t=4 503 no Retry-After", "t=4.2 200 a1"]
for label, code, headers in [("429",429,{"Retry-After":"4"}), ("503",503,{}), ("200",200,{})]:
    if code==200: break
    print(label, "retry?", r.handle_retry_on_status(code, headers), "cur",r.cur_retries,"sleeps",sleeps)

# default policy
r2=utils.Retry(max_retries=10, retry_transient_errors=False)
print("default 503 retry?", r2.handle_retry_on_status(503, {}))
