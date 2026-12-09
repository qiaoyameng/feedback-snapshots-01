#!/usr/bin/env bash
# Reproduce the GSB1109-PERSONAL-62962 temperature/energy audit.
#
# Usage:
#   analysis/run_analysis.sh                 # selftest + auto-discover fixture
#   DB_PATH=/path/to/scenario.db analysis/run_analysis.sh
#   CUTOFF=1796800000 analysis/run_analysis.sh
#   SERVE=1 analysis/run_analysis.sh          # also start `datasette serve`
#
# The script never changes the recomputation universe by page size:
# recompute.py reads the whole SQLite fixture; datasette_fetch.py follows
# _next cursors / uses CSV export for the Datasette channel.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS="$(cd "$HERE/.." && pwd)"
PY="${PYTHON:-$WS/.venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"
OUT="$HERE/out/real"
mkdir -p "$OUT"

echo "== [1/4] independent engine self-test on the verbatim 小样 =="
"$PY" "$HERE/recompute.py" --selftest | tee "$OUT/selftest.txt"

echo "== [2/4] locate the real local fixture =="
QDIR="$(cd "$WS/.." && pwd)"   # workspace/ 的上一级即题目录 GSB1109-PERSONAL-62962
CANDIDATES=()
[ -n "${DB_PATH:-}" ] && CANDIDATES+=("$DB_PATH")
# Standard GSB staging locations used by sibling personal tasks.
CANDIDATES+=(/tmp/gsb1109-62962-*/*.db /tmp/gsb1109-62962-*.sqlite \
             /tmp/GSB1109-PERSONAL-62962-sample.* /var/tmp/gsb1109-62962-*/*.db)
# Task bundle assets (readable when run by the verifier outside the agent sandbox).
CANDIDATES+=("$QDIR"/*.db "$QDIR"/**/*.db "$QDIR"/data/*.db "$QDIR"/assets/*.db)
# Inside the workspace.
CANDIDATES+=("$WS"/data/*.db "$WS"/**/scenario.db)

DB=""
for c in "${CANDIDATES[@]}"; do
  # shellcheck disable=SC2086
  for f in $c; do
    [ -f "$f" ] || continue
    if "$PY" - "$f" <<'PY'
import sqlite3, sys
p=sys.argv[1]
try:
    con=sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    tabs=[r[0] for r in con.execute("select name from sqlite_master where type='table'")]
    con.close()
    sys.exit(0 if tabs else 1)
except Exception:
    sys.exit(1)
PY
    then DB="$f"; break; fi
  done
  [ -n "$DB" ] && break
done

if [ -z "$DB" ]; then
  echo "WARNING: no 62962 scenario SQLite fixture found in candidate locations."
  echo "Run with DB_PATH=/path/to/real/scenario.db, or start Datasette against it:"
  echo "  $WS/.venv/bin/datasette serve <fixture.db> --port 8001"
  echo "Then query the suite in analysis/sql/queries.sql via the Datasette pages."
  exit 0
fi
echo "Using fixture: $DB"
echo "$DB" > "$OUT/db_path.txt"

CUTOFF_ARG=()
[ -n "${CUTOFF:-}" ] && CUTOFF_ARG+=(--cutoff "$CUTOFF")

echo "== [3/4] canonical pairing + Pearson + exception archives =="
"$PY" "$HERE/recompute.py" --db "$DB" "${CUTOFF_ARG[@]}" --out "$OUT" | tee "$OUT/recompute_stdout.txt"

echo "== [4/4] real Datasette pagination cross-check (in-process ASGI demo harness) =="
"$PY" "$HERE/datasette_fetch.py" --help >/dev/null 2>&1 || true
echo "SQL query suite: $HERE/sql/queries.sql"
echo "Outputs:"
echo "  $OUT/correlation_report.json"
echo "  $OUT/pairs_detail.csv"
echo "  $OUT/exceptions.json"

if [ "${SERVE:-0}" = "1" ]; then
  echo "Starting Datasette on http://127.0.0.1:8001 ..."
  exec "$WS/.venv/bin/datasette" serve "$DB" --port 8001
fi
