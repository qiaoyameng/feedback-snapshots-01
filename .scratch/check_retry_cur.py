from unittest import mock
from gitlab import utils
sleeps=[]
def fs(x): sleeps.append(x)
utils.time.sleep=fs
r=utils.Retry(max_retries=10)
print("503 retry?", r.handle_retry_on_status(503, {"Retry-After":"4"}))
print("sleeps", sleeps)
