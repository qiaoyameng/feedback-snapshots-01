# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # Type casting between raw CSV strings / in-memory values and the ledger's
    # canonical Ruby representations, driven by each column's declared type.
    #
    # Canonical representations:
    #   :identifier → String, byte-for-byte literal ("00123" stays "00123")
    #   :amount     → BigDecimal (exact decimal; never Float)
    #   :quantity   → Integer
    #   :text       → String
    module Typing
      AMOUNT_REGEX = /\A[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\z/.freeze
      INTEGER_REGEX = /\A[+-]?\d+\z/.freeze
      # digits-E-digits: in real-world data far more often an identifier than
      # scientific notation (see issue #345 and NUMERIC_REGEX in
      # hash_transformations.rb). "01E3" matches this.
      SCIENTIFIC_REGEX = /\A[+-]?\d+(?:\.\d+)?[eE][+-]?\d+\z/.freeze

      module_function

      # Cast a raw value to the column's canonical representation.
      # Raises IdentifierTypeError / ValueTypeError on type conflicts.
      def cast(column, raw)
        case column.type
        when :identifier then cast_identifier(column, raw)
        when :amount     then cast_amount(column, raw)
        when :quantity   then cast_quantity(column, raw)
        else # :text
          raw.nil? ? nil : raw.to_s
        end
      end

      # Serialize a canonical value back to its CSV string form. Inverse of
      # cast: cast(column, serialize(column, cast(column, raw))) preserves the
      # canonical value exactly.
      def serialize(column, value)
        return nil if value.nil?

        case column.type
        when :amount
          # to_s('F') never uses exponent notation: every significant digit is
          # written out, so a second read parses back to an equal BigDecimal.
          value.to_s('F')
        when :quantity
          value.to_s
        else
          value.to_s
        end
      end

      def cast_identifier(column, raw)
        return nil if raw.nil?
        return raw if raw.is_a?(String)

        # A non-string here means the identifier was numerically converted
        # upstream before it reached the ledger — leading zeros / literal form
        # are already lost (e.g. Integer 123 where "00123" was meant, or Float
        # 1000.0 where "01E3" was meant). Refuse to guess the original.
        raise IdentifierTypeError.new(
          "column :#{column.id} ('#{column.name}') is declared :identifier but arrived as #{raw.class} " \
          "(#{raw.inspect}) — the literal identifier was already lost to numeric conversion upstream",
          column_id: column.id, column_name: column.name, value: raw
        )
      end

      def cast_amount(column, raw)
        return nil if raw.nil? || raw == ''
        return raw if raw.is_a?(BigDecimal)
        return BigDecimal(raw) if raw.is_a?(Integer)

        if raw.is_a?(Float)
          raise ValueTypeError.new(
            "column :#{column.id} ('#{column.name}') is declared :amount but arrived as Float (#{raw.inspect}) — " \
            "Float cannot represent every decimal exactly; pass the decimal string or a BigDecimal",
            column_id: column.id, column_name: column.name, value: raw
          )
        end

        str = raw.to_s
        unless AMOUNT_REGEX.match?(str)
          raise ValueTypeError.new(
            "column :#{column.id} ('#{column.name}') is declared :amount but #{str.inspect} is not a decimal number",
            column_id: column.id, column_name: column.name, value: raw
          )
        end
        BigDecimal(str)
      end

      def cast_quantity(column, raw)
        return nil if raw.nil? || raw == ''
        return raw if raw.is_a?(Integer)

        if raw.is_a?(Float)
          # e.g. "01E3" mangled to 1000.0 before it reached the ledger.
          raise IdentifierTypeError.new(
            "column :#{column.id} ('#{column.name}') is declared :quantity but arrived as Float (#{raw.inspect}) — " \
            "the original token may have been an identifier mis-loaded as a number",
            column_id: column.id, column_name: column.name, value: raw
          )
        end

        str = raw.to_s
        return str.to_i if INTEGER_REGEX.match?(str)

        if SCIENTIFIC_REGEX.match?(str)
          if column.allows_scientific?
            decimal = BigDecimal(str)
            unless decimal.frac.zero?
              raise ValueTypeError.new(
                "column :#{column.id} ('#{column.name}') is declared :quantity but #{str.inspect} is not a whole number",
                column_id: column.id, column_name: column.name, value: raw
              )
            end
            return decimal.to_i
          end

          # "01E3" in a quantity column that did not opt into scientific
          # notation: ambiguous between an original identifier and a quantity —
          # refuse to silently pick the numeric reading.
          raise IdentifierTypeError.new(
            "column :#{column.id} ('#{column.name}') is declared :quantity but token #{str.inspect} is identifier-shaped " \
            "(digits-E-digits). Declare allows_scientific: true on the column if it is really a quantity, " \
            "or retype the column :identifier if it is an original identifier",
            column_id: column.id, column_name: column.name, value: raw
          )
        end

        raise ValueTypeError.new(
          "column :#{column.id} ('#{column.name}') is declared :quantity but #{str.inspect} is not an integer",
          column_id: column.id, column_name: column.name, value: raw
        )
      end
    end
  end
end
