#!/usr/bin/env bash
# 一键复算入口：优先使用仓库 .venv 中的 Python（已可编辑安装本仓库 joblib）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

if [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi

exec "$PYTHON" "$ROOT/run_coverage_recompute.py" "$@"
