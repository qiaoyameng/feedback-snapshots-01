# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # A column identity within a Contract. The identity (`id`) is stable across
    # contract versions even when the physical position or the header name is
    # reused — this is what lets every batch answer "which real column did this
    # value come from".
    #
    # Types:
    #   :identifier — literal string, never numerically interpreted; leading
    #                 zeros and identifier-shaped tokens ("00123", "01E3") are
    #                 preserved byte-for-byte.
    #   :amount     — exact decimal (BigDecimal); never Float, so values like
    #                 9007199254740993.25 keep every significant digit.
    #   :quantity   — Integer. Scientific notation ("1E3") is rejected as a
    #                 mis-loaded identifier unless the column explicitly sets
    #                 `allows_scientific: true`.
    #   :text       — literal string, no interpretation.
    class Column
      TYPES = %i[identifier amount quantity text].freeze

      attr_reader :id, :name, :type

      def initialize(id, name:, type:, allows_scientific: false)
        @id = id.to_sym
        @name = name.to_s
        @type = type.to_sym
        raise ArgumentError, "unknown column type #{type.inspect} (valid: #{TYPES.inspect})" unless TYPES.include?(@type)

        @allows_scientific = allows_scientific == true
      end

      def allows_scientific?
        @allows_scientific
      end

      def identifier?
        @type == :identifier
      end

      def amount?
        @type == :amount
      end

      def quantity?
        @type == :quantity
      end

      def text?
        @type == :text
      end
    end
  end
end
