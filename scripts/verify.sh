#!/usr/bin/env bash
# One-command verification for the GSB1109-PERSONAL-62900 order update task.
# Runs the focused test suite, the real-HTTP scenario reproduction (with an
# in-process fallback when loopback sockets are sandboxed), and the 200k
# interleaved latency/memory gate.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

if [[ -x ".venv/bin/python" ]]; then
  PY=".venv/bin/python"
else
  PY="python3"
fi

echo "== 1/3 Marshmallow baseline + order subsystem tests =="
"${PY}" -m pytest -q \
  tests/test_order_api.py \
  tests/test_order_http.py \
  tests/test_deserialization.py \
  tests/test_decorators.py \
  tests/test_error_store.py \
  tests/test_schema.py

echo
echo "== 2/3 End-to-end scenario: normal / late failure / concurrent retry =="
"${PY}" scripts/verify_order_scenario.py

echo
echo "== 3/3 200k interleaved messages: p95 overhead <= 10%, RSS delta <= 64 MiB =="
"${PY}" scripts/bench_order_pipeline.py --gate --n 200000

echo
echo "All verification steps completed successfully."
