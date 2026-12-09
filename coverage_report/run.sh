#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
.venv/bin/python coverage_report/build.py --output coverage_report/coverage.sqlite3
.venv/bin/datasette -c coverage_report/datasette.yaml --plugins-dir coverage_report/plugins
