# frozen_string_literal: true

require "digest"

class CSV
  module Archive
    # The last physically confirmed position in a scroll.
    class Checkpoint
      attr_reader :offset
      attr_reader :line_number
      attr_reader :receipt
      attr_reader :last_receipt
      attr_reader :identity
      attr_reader :record_count

      def initialize(offset:, line_number:, receipt:, last_receipt: nil, identity: nil, record_count: 0)
        @offset = offset
        @line_number = line_number
        @receipt = receipt
        @last_receipt = last_receipt
        @identity = identity
        @record_count = record_count
      end

      alias_method :position, :offset
      alias_method :boundary, :offset
      alias_method :lineno, :line_number

      def record_receipt
        @last_receipt
      end

      def to_h
        {
          offset: @offset,
          line_number: @line_number,
          receipt: @receipt,
          last_receipt: @last_receipt,
          identity: @identity,
          record_count: @record_count,
        }
      end
    end
  end
end
