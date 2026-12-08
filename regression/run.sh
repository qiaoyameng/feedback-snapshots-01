#!/usr/bin/env bash
#
# GSB1109-PERSONAL-62921 — 干线试车双格式回归套件终端入口。
#
# 用法（在仓库根目录或任意目录均可）：
#   ./regression/run.sh                 # 跑全部回归
#   ./regression/run.sh --tag ~scale     # 透传 RSpec 参数（例如排除万工序规格）
#   ./regression/run.sh regression/spec/commission/end_to_end_62921_spec.rb
#
# 该脚本只使用仓库内预置的 vendored Ruby/RSpec 与本仓库 lib/ 下的真实
# Dry::Schema，不访问网络，也不依赖系统 gem。
set -euo pipefail

REG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$REG_DIR/.." && pwd)"
VENDOR_RUBY_DIR="$ROOT/.gems/ruby/4.0.0/bin"

if [[ ! -x "$VENDOR_RUBY_DIR/ruby" ]]; then
  echo "找不到 vendored Ruby：$VENDOR_RUBY_DIR/ruby" >&2
  echo "请先按 .feedback/README.md 准备依赖，或使用 .gsb/Gemfile 安装。" >&2
  exit 2
fi

# 让 vendored Ruby 找到随仓库交付的 gem（rspec / dry-* 等）。
export GEM_HOME="$ROOT/.gems/ruby/4.0.0"
export GEM_PATH="$ROOT/.gems/ruby/4.0.0"
export PATH="$VENDOR_RUBY_DIR:$PATH"
# 夹具/回执含大量 UTF-8 中文；最小 locale 环境下也按 UTF-8 运行。
export LANG="${LANG:-en_US.UTF-8}"
export LC_ALL="${LC_ALL:-$LANG}"
# 回归产物全部落在 regression/.run，避免污染仓库其它目录。
export COMMISSION_RUN_DIR="$REG_DIR/.run"

cd "$REG_DIR"

exec "$VENDOR_RUBY_DIR/ruby" "$VENDOR_RUBY_DIR/rspec" \
  --options /dev/null \
  --color \
  -I"$ROOT/lib" \
  -I"$REG_DIR/lib" \
  -r"$REG_DIR/spec/spec_helper.rb" \
  "$@"
