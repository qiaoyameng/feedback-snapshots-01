#!/usr/bin/env bash
# End-to-end reproduction of the two-factory waiting-time compliance report.
#
#   1. regenerate the offline Prometheus text scrapes with prometheus_client
#   2. issue every versioned report (JSON + Chinese Markdown 小报 + index)
#   3. run the executable specification tests
#   4. replay every issued edition twice from its pinned archives
#   5. run the headline narrative checks
#
# Everything is offline; no network service is required.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -x "${ROOT}/.venv/bin/python" ]]; then
  PY="${ROOT}/.venv/bin/python"
else
  PY="$(command -v python3)"
fi

cd "${ROOT}"

echo "== [1/5] 生成真实 Prometheus 文本离线抓取 =="
"${PY}" -m waiting_report.cli generate

echo "== [2/5] 签发全部版次小报 =="
"${PY}" -m waiting_report.cli issue-all

echo "== [3/5] 运行任务规格测试 =="
"${PY}" -m pytest -q -o addopts= tests/test_waiting_report.py

echo "== [4/5] 各版次从钉住档案重放两次 =="
for edition in WRR-20261201-W1-V1 WRR-20261201-W1-V2 WRR-20261202-W2 WRR-20261203-ALL; do
  "${PY}" -m waiting_report.cli replay "${edition}" --times 2
done

echo "== [5/5] 头条核对 =="
"${PY}" -m waiting_report.cli check

echo
echo "完成。入口产物："
echo "  reports/SUMMARY.md"
echo "  reports/issues/<版次>/report.md"
echo "  reports/issues/<版次>/report.json"
echo "  reports/replay/<版次>.json"
