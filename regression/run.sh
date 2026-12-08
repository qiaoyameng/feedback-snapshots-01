#!/bin/sh
# frozen_string_literal: true

# Repeatable terminal entry point for the data-dictionary Dry::Schema
# nested-rule regression.
#
# Usage:
#   ./regression/run.sh            # human report, exits non-zero on failure
#   ./regression/run.sh --json     # JSON report
#
# Environment overrides:
#   DDR_RUBY=/path/to/ruby         use this Ruby interpreter
#   DDR_GEM_HOME=/path/to/gemhome  use this GEM_HOME/GEM_PATH
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(dirname "$SCRIPT_DIR")

DEFAULT_RUBY="$ROOT/.gems/ruby/4.0.0/bin/ruby"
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

# The repository's own dry-schema source is loaded from lib/; regression code
# lives under regression/lib (run.rb adds it itself as well).
exec "$RUBY_BIN" -I"$ROOT/lib" -I"$SCRIPT_DIR/lib" "$SCRIPT_DIR/run.rb" "$@"
