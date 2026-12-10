#!/usr/bin/env ruby
# frozen_string_literal: true

# Entry point for the two-factory WIP progress reconciliation task.
#
#   ruby solution.rb [JOB_DIR] [OUTPUT_DIR] [--input DIR] [--output DIR]
#
# With no arguments it auto-discovers ./data, ./input or the bundled
# examples/scenario/data fixture. See WIP_MERGE.md for the input contract
# and the rule-to-output traceability map.

require_relative "lib/wip_merge/cli"

exit WipMerge::CLI.start(ARGV)
