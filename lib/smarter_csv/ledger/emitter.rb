# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # Emits a batch to an endpoint as CSV. Every amount is checked against the
    # endpoint's granted precision *before* anything is written: a value that
    # cannot be represented exactly within the grant raises
    # UnemittableValueError naming the column — the ledger never rounds,
    # truncates, or otherwise changes a value to make it fit.
    class Emitter
      def initialize(policy)
        @policy = policy
      end

      # Validate the whole batch against the endpoint's scope and grants.
      # Returns the emittable columns when clean; raises ScopeError or
      # UnemittableValueError otherwise.
      def validate!(batch, endpoint)
        columns = endpoint.scoped_columns(batch.contract)
        columns.each do |column|
          next unless column.amount?

          grant = @policy.effective_grant(
            endpoint: endpoint.name, contract: batch.contract.id, column: column.id, batch: batch.batch_seq
          )
          if grant.nil?
            raise ScopeError.new(
              "endpoint #{endpoint.name.inspect} has no precision grant for column :#{column.id} " \
              "of contract #{batch.contract.id} at batch #{batch.batch_seq}",
              contract_id: batch.contract.id, column_id: column.id, endpoint: endpoint.name
            )
          end

          batch.rows.each do |row|
            value = row[column.id]
            check_value!(batch, endpoint, column, value, grant) unless value.nil?
          end
        end
        columns
      end

      # Emit the batch as a CSV string addressed to the endpoint, using the
      # endpoint's own header names. Raises unless every value is emittable.
      #
      # Rows are keyed by column id (unique) and the endpoint's header names
      # are applied via map_headers — two columns may legitimately share a
      # header name, and a name-keyed row would silently collapse them.
      def emit(batch, endpoint, col_sep: ',', row_sep: "\n", quote_char: '"')
        columns = validate!(batch, endpoint)
        keys = columns.map(&:id)
        header_map = columns.to_h { |column| [column.id, endpoint.header_for(batch.contract, column)] }

        SmarterCSV.generate(col_sep: col_sep, row_sep: row_sep, quote_char: quote_char,
                            headers: keys, map_headers: header_map, discover_headers: false) do |writer|
          batch.rows.each do |row|
            out = {}
            columns.each { |column| out[column.id] = Typing.serialize(column, row[column.id]) }
            writer << out
          end
        end
      end

      private

      def check_value!(batch, endpoint, column, value, grant)
        if grant.scale && value != value.round(grant.scale)
          raise UnemittableValueError.new(
            "column :#{column.id} ('#{column.name}') value #{value.to_s('F')} cannot be emitted to endpoint " \
            "#{endpoint.name.inspect}: granted precision is #{grant.scale} decimal places and the value would " \
            "have to change to fit",
            contract_id: batch.contract.id, column_id: column.id, column_name: column.name,
            endpoint: endpoint.name, value: value, reason: :scale, grant: grant.to_h
          )
        end

        if grant.significant_digits && significant_digits(value) > grant.significant_digits
          raise UnemittableValueError.new(
            "column :#{column.id} ('#{column.name}') value #{value.to_s('F')} cannot be emitted to endpoint " \
            "#{endpoint.name.inspect}: it carries #{significant_digits(value)} significant digits but the granted " \
            "precision is #{grant.significant_digits}",
            contract_id: batch.contract.id, column_id: column.id, column_name: column.name,
            endpoint: endpoint.name, value: value, reason: :significant_digits, grant: grant.to_h
          )
        end
      end

      # Significant decimal digits of a BigDecimal (leading zeros excluded,
      # trailing and fraction digits included — consistent with the reader's
      # decimal_precision: :auto threshold).
      def significant_digits(decimal)
        _sign, digits, _base, _exponent = decimal.split
        digits.sub(/\A0+/, '').length
      end
    end
  end
end
