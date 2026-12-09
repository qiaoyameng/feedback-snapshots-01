#!/usr/bin/env bash
# Offline replay of the sealed scrape diagnostic.
#
#   1. rebuild the deterministic sealed captures;
#   2. run the focused test suite;
#   3. render the report for the reference capture;
#   4. prove the shuffled re-send and the history re-issue reproduce it.
#
# No network access is required.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT"

PY="${ROOT}/.venv/bin/python"
export PYTHONPATH="${ROOT}/tools"

SEALED="${HERE}/fixtures/sealed"
REFERENCE="${SEALED}/worked-example-reference.json"

echo "== rebuilding sealed captures =="
"$PY" "${HERE}/fixtures/build_fixtures.py" "$SEALED" >/dev/null

echo "== tests =="
"$PY" -m pytest -q -o addopts= "${HERE}/tests"

echo "== reference report =="
"$PY" -m scrape_pair_diag report "${SEALED}/worked-example.tar" \
    --json "${SEALED}/worked-example-report.json"

echo "== replay invariance =="
for capture in worked-example worked-example-shuffled worked-example-history; do
    printf '%-28s ' "$capture"
    "$PY" -m scrape_pair_diag verify "${SEALED}/${capture}.tar" \
        --against "$REFERENCE" | tail -1
done
