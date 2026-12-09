#!/usr/bin/env bash
# End-to-end acceptance check for the store-pilot ticket-cluster analysis.
#
# Runs the focused pytest acceptance suite and, with --perf, the 120k-row
# incremental-update threshold benchmark (time ratio < 0.5 and incremental
# peak RSS <= 96 MiB).
#
# Usage:
#   scripts/verify_store_pilot.sh          # functional + HTTP + cache checks
#   scripts/verify_store_pilot.sh --perf   # additionally run the 120k perf check
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${ROOT}/.venv/bin/python"
if [[ ! -x "${PY}" ]]; then
  PY="python3"
fi

cd "${ROOT}"

echo "==> Store-pilot acceptance tests"
"${PY}" -m pytest -q -o addopts= \
  tests/test_store_pilot_analysis.py \
  tests/test_allowed_resources.py \
  tests/test_actions_sql.py \
  --asyncio-mode=auto

if [[ "${1:-}" == "--perf" ]]; then
  echo "==> 120k-row incremental update benchmark"
  "${PY}" -m datasette.store_pilot.perf check --rows 120000
fi

echo "All store-pilot verification checks passed."
