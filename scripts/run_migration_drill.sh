#!/usr/bin/env bash
# Run the CloudEvents v0.3 -> v1 migration ledger acceptance drill.
#
# Usage:
#   scripts/run_migration_drill.sh [EVENTS] [WORKDIR]
#
# Defaults: 100000 events, workdir under the system temp directory.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EVENTS="${1:-100000}"
WORKDIR="${2:-${TMPDIR:-/tmp}/gsb-migration-drill-100k}"

PYTHON="${REPO_ROOT}/.venv/bin/python"
if [[ ! -x "${PYTHON}" ]]; then
  PYTHON="$(command -v python3)"
fi

cd "${REPO_ROOT}"
exec "${PYTHON}" -u -m cloudevents.migration.drill run \
  --workdir "${WORKDIR}" \
  --events "${EVENTS}" \
  --workers 8 \
  --concurrent-events 10000 \
  --supplement-count 50
