# frozen_string_literal: true

# Data Dictionary nested-rule regression harness for Dry::Schema.
#
# This library is intentionally self-contained: it loads the repository's own
# Dry::Schema from `-Ilib` and exercises real compiled Processors.  The
# executable entry point is `regression/run.rb` (via `regression/run.sh`);
# `spec/regression/data_dictionary_regression_spec.rb` wraps the same checks
# for the RSpec suite.

require "dry/schema"
require "dry/schema/version"

require_relative "ddr/canonical"
require_relative "ddr/filters"
require_relative "ddr/dictionary"
require_relative "ddr/compiler"
require_relative "ddr/registry"
require_relative "ddr/receipts"
require_relative "ddr/docs_page"
require_relative "ddr/world"
require_relative "ddr/forensics"
require_relative "ddr/scale_catalog"

module DDR
  VERSION = "1.0.0"

  # Raised by assertion helpers inside checks.
  class CheckFailure < StandardError; end

  # A single named regression check with its result.
  class Check
    attr_reader :section, :name, :status, :detail, :duration_ms

    def initialize(section:, name:, &block)
      @section = section
      @name = name
      @block = block
      @status = :pending
      @detail = nil
      @duration_ms = 0.0
    end

    def run!
      start = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      @block.call
      @status = :passed
    rescue CheckFailure => error
      @status = :failed
      @detail = error.message
    rescue StandardError => error
      @status = :error
      @detail = "#{error.class}: #{error.message}\n#{error.backtrace.first(8).join("\n")}"
    ensure
      @duration_ms = ((Process.clock_gettime(Process::CLOCK_MONOTONIC) - start) * 1000.0).round(2)
    end

    def passed?
      @status == :passed
    end

    def full_name
      "[#{@section}] #{@name}"
    end
  end

  # Collects checks and run-level metrics.
  class Report
    attr_reader :checks, :metrics, :started_at, :finished_at

    def initialize
      @checks = []
      @metrics = {}
      @started_at = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      @finished_at = nil
    end

    def add(check)
      @checks << check
      check
    end

    def record_metric(key, value)
      @metrics[key] = value
    end

    def finish!
      @finished_at = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    end

    def failures
      @checks.reject(&:passed?)
    end

    def ok?
      failures.empty?
    end

    def duration_ms
      return 0.0 unless @finished_at

      ((@finished_at - @started_at) * 1000.0).round(2)
    end

    def counts
      tally = Hash.new(0)
      @checks.each { |check| tally[check.status] += 1 }
      tally
    end

    def to_h
      {
        ok: ok?,
        duration_ms: duration_ms,
        counts: counts,
        metrics: @metrics,
        checks: @checks.map do |check|
          {
            section: check.section,
            name: check.name,
            status: check.status,
            detail: check.detail,
            duration_ms: check.duration_ms
          }
        end
      }
    end
  end

  # Tiny assertion DSL used by scenario sections.
  module Assertions
    def assert(condition, message = "expected condition to be truthy")
      raise CheckFailure, message unless condition
    end

    def assert_equal(expected, actual, label = nil)
      return if expected == actual

      raise CheckFailure, "#{label || 'values'} mismatch: expected #{expected.inspect}, got #{actual.inspect}"
    end

    def assert_include(collection, item, label = nil)
      return if collection.include?(item)

      raise CheckFailure, "#{label || 'collection'} expected to include #{item.inspect}; got #{collection.inspect[0, 500]}"
    end

    def assert_kind_of(klass, object, label = nil)
      return if object.is_a?(klass)

      raise CheckFailure, "#{label || 'object'} expected #{klass}, got #{object.class}"
    end
  end
end
