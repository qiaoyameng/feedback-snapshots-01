# frozen_string_literal: true

# Minimal Test::Unit-compatible fallback used only when the test-unit gem
# is not installed (e.g. offline environments). It implements just the
# assertions and the auto-runner needed by the device status archiver
# tests. When test-unit is available it is always preferred.
module Test
  module Unit
    class AssertionFailedError < StandardError; end

    module Assertions
      def assert(condition = nil, message = nil)
        condition = yield if block_given?
        return if condition
        raise AssertionFailedError, (message || "assertion failed")
      end

      def assert_equal(expected, actual, message = nil)
        return if expected == actual
        raise AssertionFailedError,
              (message || "expected: #{expected.inspect}\n  but was: #{actual.inspect}")
      end

      def assert_not_equal(expected, actual, message = nil)
        return if expected != actual
        raise AssertionFailedError,
              (message || "expected != #{expected.inspect}")
      end

      def assert_operator(actual, operator, expected, message = nil)
        return if actual.public_send(operator, expected)
        raise AssertionFailedError,
              (message || "expected #{actual.inspect} #{operator} #{expected.inspect}")
      end

      def assert_raise(*classes)
        begin
          yield
        rescue *classes
          return
        rescue StandardError => error
          raise AssertionFailedError,
                "expected #{classes.inspect} but #{error.class} was raised"
        end
        raise AssertionFailedError, "expected #{classes.inspect} to be raised"
      end
    end

    class TestCase
      include Assertions

      class << self
        def inherited(subclass)
          TestCase.subclasses << subclass
          super
        end

        def subclasses
          @subclasses ||= []
        end
      end

      def self.run_all
        failures = 0
        tests = 0
        subclasses.each do |klass|
          klass.public_instance_methods(true).grep(/\Atest_/).each do |method|
            tests += 1
            begin
              klass.new.send(method)
              print "."
            rescue StandardError, ScriptError => error
              failures += 1
              print "F"
              $stderr.puts("\n#{klass}##{method}: #{error.class}: #{error.message}")
              $stderr.puts(error.backtrace.first(5).map { |line| "  #{line}" })
            end
          end
        end
        puts("\n#{tests} tests, #{failures} failures")
        failures.zero?
      end
    end
  end
end

at_exit do
  exit(Test::Unit::TestCase.run_all ? 0 : 1)
end
