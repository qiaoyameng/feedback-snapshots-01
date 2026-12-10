#!/usr/bin/env sh
# Reproduce the GSB1109-PERSONAL-63032 narrative scenario end to end:
#   1. (re)build the canonical fixture source volumes
#   2. run the two-factory reconciliation into examples/scenario/output
#   3. run the 191-check regression suite
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)
cd "$ROOT"

ruby examples/scenario/build_fixtures.rb
rm -rf examples/scenario/output
ruby solution.rb examples/scenario/data examples/scenario/output
ruby test/wip_merge/wip_merge_test.rb
