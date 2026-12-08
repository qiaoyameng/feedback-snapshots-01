# frozen_string_literal: true

module WarehouseLedger
  # Base error for all ledger failures.
  class Error < StandardError; end

  # Raised when an incoming roster row or intake event fails Dry::Schema.
  class ValidationError < Error
    attr_reader :result

    def initialize(result)
      @result = result
      super("validation failed: #{result.errors.to_h.inspect}")
    end
  end

  # Raised when a transfer references unknown shifts or an unknown part.
  class ReferenceError < Error; end

  # Raised when an event is replayed against a store that already saw it.
  class DuplicateEventError < Error; end
end
