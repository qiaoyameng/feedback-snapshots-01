#!/usr/bin/env bash
# 启动“工单时效诊断” Datasette（含诊断元数据、罐头查询与 /workorder 诊断台插件）。
# 用法:
#   bash workorder_diagnostic/bin/serve.sh              # 默认 127.0.0.1:8001
#   bash workorder_diagnostic/bin/serve.sh 8010         # 指定端口
#   bash workorder_diagnostic/bin/serve.sh 8010 --reload
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG="$(cd "${HERE}/.." && pwd)"
ROOT="$(cd "${PKG}/.." && pwd)"
DB="${PKG}/data/workorder_diagnostic.db"
METADATA="${PKG}/metadata.json"
PLUGINS_DIR="${PKG}/datasette_plugin"
PORT="${1:-${PORT:-8001}}"
if [[ $# -ge 1 ]]; then
  shift
fi
EXTRA_ARGS=("$@")

if [[ ! -f "${DB}" ]]; then
  echo "诊断库不存在，先构建：" >&2
  echo "  \"${ROOT}/.venv/bin/python\" \"${PKG}/bin/build_diagnostic.py\"" >&2
  exit 2
fi

if [[ -x "${ROOT}/.venv/bin/datasette" ]]; then
  DS=("${ROOT}/.venv/bin/datasette")
elif command -v datasette >/dev/null 2>&1; then
  DS=("$(command -v datasette)")
else
  PY="${ROOT}/.venv/bin/python"
  [[ -x "${PY}" ]] || PY="$(command -v python3)"
  DS=("${PY}" -m datasette)
fi

echo "启动 Datasette: http://127.0.0.1:${PORT}/"
echo "诊断台:         http://127.0.0.1:${PORT}/workorder"
echo "关键对照 JSON:   http://127.0.0.1:${PORT}/workorder_diagnostic/key_cases_compare.json"
echo "面板桥接 JSON:   http://127.0.0.1:${PORT}/workorder_diagnostic/panel_bridge.json"
exec "${DS[@]}" serve "${DB}" \
  --metadata "${METADATA}" \
  --plugins-dir "${PLUGINS_DIR}" \
  --host 127.0.0.1 \
  --port "${PORT}" \
  ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
