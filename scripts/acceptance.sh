#!/usr/bin/env bash
set -euo pipefail

# Reproduce every acceptance claim in one command.  Run from the repository
# root.  Results are written to .work/ and are safe to compare across runs.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"

echo "[1/4] PostgreSQL offline upgrade and downgrade SQL"
"$PYTHON" -m amount_contract.cli --postgres-offline --output .work/pg_offline.json >/dev/null

echo "[2/4] SQLite upgrade, mixed-epoch ingest, corrections, downgrade, readback"
"$PYTHON" -m amount_contract.cli --db .work/acceptance.sqlite --output .work/seed.json >/dev/null

echo "[3/4] 100,000-row full import and sparse 317-row local revalidation"
"$PYTHON" -m amount_contract.cli \
  --large --db .work/large.sqlite --limit 100000 --corrections 317 \
  --output .work/large.json >/dev/null

echo "[4/4] Regression suite"
"$PYTHON" -m pytest -p no:rerunfailures amount_contract/tests -q

echo
echo "Reports:"
echo "  .work/pg_offline.json"
echo "  .work/seed.json"
echo "  .work/large.json"
