#!/usr/bin/env ruby
# frozen_string_literal: true

# Reusable entry point for the Sequel column-source regression.
#
#   ruby regression/column_source/run_regression.rb
#
# Runs the full variant matrix against a real SQLite database (sqlite3 CLI),
# prints the generated SQL, per-variant groups and the traced column sources,
# and exits non-zero if any self-comparing invariant fails.
require_relative "boot"

report = ColumnSourceRegression::SuiteRunner.run
$stdout.puts report.render_text

if report.passed?
  $stdout.puts "\nREGRESSION RESULT: PASS (#{report.checks.length} checks)"
  exit 0
else
  $stderr.puts "\nREGRESSION RESULT: FAIL (#{report.failures.length}/#{report.checks.length} failed)"
  report.failures.each { |check| $stderr.puts "  - #{check.id} #{check.title}: #{check.detail}" }
  exit 1
end
