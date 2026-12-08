#!/bin/sh
# frozen_string_literal: true

# Run the RSpec mirror of the data-dictionary regression with the prepared
# offline gem environment.  Extra arguments are forwarded to rspec after the
# regression spec path, e.g.
#   ./regression/run_spec.sh --seed 1234
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(dirname "$SCRIPT_DIR")

DEFAULT_RUBY="$ROOT/.gems/ruby/4.0.0/bin/ruby"
DEFAULT_RSPEC="$ROOT/.gems/ruby/4.0.0/bin/rspec"
DEFAULT_GEM_HOME="$ROOT/.gems/ruby/4.0.0"

if [ -n "${DDR_RUBY:-}" ]; then
  RUBY_BIN="$DDR_RUBY"
elif [ -x "$DEFAULT_RUBY" ]; then
  RUBY_BIN="$DEFAULT_RUBY"
else
  RUBY_BIN="${RUBY:-ruby}"
fi

if [ -z "${DDR_GEM_HOME:-}" ] && [ -d "$DEFAULT_GEM_HOME" ]; then
  export GEM_HOME="$DEFAULT_GEM_HOME"
  export GEM_PATH="$DEFAULT_GEM_HOME"
fi

cd "$ROOT"
exec "$RUBY_BIN" -Ilib -Ispec "$DEFAULT_RSPEC" \
  spec/regression/data_dictionary_regression_spec.rb "$@"
