#!/usr/bin/env bash
# One-command replay of the GSB1109-PERSONAL-63015 forensic sample kit.
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-../.venv/bin/python}"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi

echo "==> [1/4] rebuild deterministic samples"
"$PY" build_samples.py

echo "==> [2/4] seam mutation probe"
"$PY" seam_probe.py >/dev/null

echo "==> [3/4] diagnosis with self-checks"
"$PY" diagnose.py --check

echo "==> [4/4] pytest replay module"
"$PY" -m pytest ../tests/test_forensic_63015.py -q -o addopts=

echo "All replay steps completed. See DIAGNOSIS.md and out/diagnosis.json."
