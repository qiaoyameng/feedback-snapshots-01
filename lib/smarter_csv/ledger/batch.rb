# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # A received (or to-be-sent) batch: rows of canonically typed values keyed
    # by stable column id, plus the provenance needed to trace every value
    # back to its true column identity.
    class Batch
      include Enumerable

      attr_reader :contract, :batch_seq, :rows, :source_headers

      def initialize(contract:, batch_seq:, rows:, source_headers: nil)
        @contract = contract
        @batch_seq = batch_seq
        @rows = rows
        @source_headers = source_headers # physical header names as received, in order
      end

      def each(&block)
        rows.each(&block)
      end

      def size
        rows.size
      end

      # 回查列身份: the true column identity behind a physical position or a
      # column id. Positions refer to the physical layout of the source file.
      def column_identity(ref)
        case ref
        when Integer then contract.column_at(ref)
        else contract.column(ref)
        end
      end

      # The physical position a column occupied in the source file.
      def position_of(column_id)
        contract.columns.index { |col| col.id == column_id.to_sym }
      end
    end
  end
end
