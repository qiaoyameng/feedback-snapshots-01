# frozen_string_literal: true

# Minimal test/unit-compatible assertion layer used because this environment
# has no network access and cannot install test-unit or minitest. It provides
# just enough assertion/runner behavior for the reconciliation tests.
module ReconciliationTestCase
  class AssertionFailure < StandardError; end

  def self.included(base)
    base.extend(ClassMethods)
    base.instance_variable_set(:@test_methods, [])
  end

  module ClassMethods
    def test_methods
      ancestors
        .select { |ancestor| ancestor.instance_variable_defined?(:@test_methods) }
        .flat_map { |ancestor| ancestor.instance_variable_get(:@test_methods) }
    end

    def test(name, &block)
      @test_methods << name
      define_method("test_#{name}", &block)
    end

    def run
      failures = []
      tests = test_methods.uniq
      tests.each do |name|
        instance = allocate
        instance.instance_variable_set(:@assertion_count, 0)
        begin
          instance.send(:setup) if instance.respond_to?(:setup, true)
          instance.send("test_#{name}")
          print "."
        rescue StandardError => error
          failures << [name, error]
          print "F"
        end
      end
      puts
      failures.each do |name, error|
        puts "Failure: #{name}: #{error.class}: #{error.message}"
        puts error.backtrace.reject { |line| line.include?(__FILE__) }.first(5)
      end
      puts "#{tests.size} tests, #{failures.size} failures"
      failures.empty?
    end
  end

  private

  def assert(condition, message = "expected truthy value")
    @assertion_count = (@assertion_count || 0) + 1
    raise AssertionFailure, message unless condition
  end

  def assert_equal(expected, actual, message = nil)
    @assertion_count = (@assertion_count || 0) + 1
    return if expected == actual

    raise AssertionFailure,
          "#{message || 'values differ'}\n  expected: #{expected.inspect}\n" \
          "  actual:   #{actual.inspect}"
  end

  def assert_nil(actual, message = nil)
    assert_equal(nil, actual, message || "expected nil")
  end

  def refute(condition, message = "expected falsy value")
    assert(!condition, message)
  end

  def refute_nil(actual, message = "expected non-nil")
    assert(!actual.nil?, message)
  end

  def assert_raises(exception_class, message = nil)
    @assertion_count = (@assertion_count || 0) + 1
    begin
      yield
    rescue exception_class => error
      return error
    rescue StandardError => error
      raise AssertionFailure,
            "#{message || 'wrong exception'}: expected " \
            "#{exception_class}, got #{error.class}: #{error.message}"
    end
    raise AssertionFailure,
          "#{message || 'expected exception'} #{exception_class} was not raised"
  end

  def assert_includes(collection, member, message = nil)
    @assertion_count = (@assertion_count || 0) + 1
    return if collection.include?(member)

    raise AssertionFailure,
          "#{message || 'collection missing member'}\n  member: " \
          "#{member.inspect}\n  collection: #{collection.inspect}"
  end
end
