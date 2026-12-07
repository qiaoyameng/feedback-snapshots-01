# frozen_string_literal: true

# Reusable Sequel column-source regression for the daily-settlement UNION ALL
# query. Runs the same self-comparing variant matrix as
# regression/column_source/run_regression.rb and exposes every invariant as a
# standalone minitest case.
#
# Run directly:
#   ruby -Ilib -Ispec spec/regression/column_source_union_spec.rb
# or via the standalone runner:
#   ruby regression/column_source/run_regression.rb

require "minitest/autorun"
require_relative "../../regression/column_source/boot"

COLUMN_SOURCE_REPORT = ColumnSourceRegression::SuiteRunner.run

class ColumnSourceUnionRegressionSpec < Minitest::Test
  COLUMN_SOURCE_REPORT.checks.each do |check|
    define_method(:"test_#{check.id}") do
      assert(check.ok,
             "#{check.id} #{check.title}\n#{check.detail}")
    end
  end

  def test_regression_matrix_was_executed
    assert_operator COLUMN_SOURCE_REPORT.checks.length, :>=, 20,
                    "expected the full variant matrix to run"
    assert_empty COLUMN_SOURCE_REPORT.failures.map { |check| "#{check.id}: #{check.detail}" }
  end
end
