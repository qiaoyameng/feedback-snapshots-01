# frozen_string_literal: true

class CSV
  module Archive
    # Base class for all CSV::Archive errors.
    class Error < CSV::MalformedCSVError
      def initialize(message, line_number = 0)
        super
      end
    end

    # Raised when a continuation page does not belong to the pending record.
    class MismatchError < Error
      attr_reader :offset
      attr_reader :line_number
      alias_method :lineno, :line_number
      alias_method :position, :offset

      def initialize(message, offset:, line_number:)
        @offset = offset
        @line_number = line_number
        super(message, line_number)
      end
    end

    # Raised when a stream is finalized while a quoted record is still open.
    class IncompleteRecordError < Error
      attr_reader :offset
      attr_reader :line_number
      alias_method :lineno, :line_number
      alias_method :position, :offset

      def initialize(message, offset:, line_number:)
        @offset = offset
        @line_number = line_number
        super(message, line_number)
      end
    end
  end
end
