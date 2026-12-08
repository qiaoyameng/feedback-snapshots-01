#!/usr/bin/env bash
# GSB1109-PERSONAL-62921 干线试车双格式回归 —— 仓库根便捷入口。
# 等价于 ./regression/run.sh，所有参数原样透传。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$ROOT/regression/run.sh" "$@"
