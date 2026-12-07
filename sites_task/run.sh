#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CMD="${1:-all}"
exec "${ROOT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/sites_reconcile.py" "${CMD}"
