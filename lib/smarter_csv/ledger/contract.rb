# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # A versioned contract: an ordered list of column identities.
    #
    # Two columns may share the same header `name` (e.g. an old and a new
    # "code" column); their `id`s are always distinct. When a new contract
    # version swaps the physical order of same-named columns, the identities
    # stay put — only their positions change — so every received batch can be
    # traced back to the true column identity via `batch.contract`.
    class Contract
      attr_reader :id, :version, :columns

      def initialize(id, version: 1, columns:)
        @id = id.to_s
        @version = version
        @columns = columns.map do |col|
          col.is_a?(Column) ? col : Column.new(col[:id], name: col[:name], type: col[:type], allows_scientific: col.fetch(:allows_scientific, false))
        end
        ids = @columns.map(&:id)
        duplicates = ids.tally.select { |_, count| count > 1 }.keys
        raise ArgumentError, "duplicate column ids in contract #{@id}: #{duplicates.inspect}" unless duplicates.empty?
        raise ArgumentError, "contract #{@id} must declare at least one column" if @columns.empty?
      end

      # Look up the true column identity by its stable id.
      def column(id)
        @columns.find { |col| col.id == id.to_sym }
      end

      # The column expected at a physical position (0-based).
      def column_at(position)
        @columns[position]
      end

      # All columns carrying a given header name (more than one when the
      # contract contains same-named columns).
      def columns_named(name)
        @columns.select { |col| col.name == name.to_s }
      end

      # Resolve a file's physical header line (array of strings, in order) to
      # the contract's column identities, position by position. Raises
      # ColumnIdentityConflict when the physical layout does not match this
      # contract version — including the same-name swap case.
      #
      # Returns an Array of Column, one per physical position.
      def resolve(file_headers)
        file_headers = file_headers.map(&:to_s)
        if file_headers.size != @columns.size
          raise ColumnIdentityConflict.new(
            "contract #{@id} v#{@version} declares #{@columns.size} columns, but the file has #{file_headers.size}: #{file_headers.inspect}",
            contract_id: @id, version: @version
          )
        end

        file_headers.each_with_index.map do |header, position|
          expected = @columns[position]
          next expected if header == expected.name

          # The file's header at this position does not match. If the header
          # belongs to a *different* column of this same contract, the physical
          # order was shifted (the classic same-name swap) — report both ends.
          other = @columns.each_with_index.find { |col, idx| col.name == header && idx != position }&.first
          message =
            if other
              "header '#{header}' at physical position #{position} belongs to column :#{other.id} " \
              "(declared at position #{@columns.index(other)}), but contract #{@id} v#{@version} expects column " \
              ":#{expected.id} ('#{expected.name}') there — physical column order does not match this contract version"
            else
              "unknown header '#{header}' at physical position #{position}: contract #{@id} v#{@version} expects " \
              ":#{expected.id} ('#{expected.name}')"
            end
          raise ColumnIdentityConflict.new(
            message,
            contract_id: @id, version: @version, header: header, position: position, expected: expected.id
          )
        end
      end
    end
  end
end
