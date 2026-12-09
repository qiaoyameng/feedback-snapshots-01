# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # Receives CSV batches against a contract: resolves the physical headers
    # to column identities, then casts every value to its column's canonical
    # representation. Identifiers stay literal, amounts become exact
    # BigDecimals, quantities become Integers.
    class Receiver
      # Receive a CSV batch from a path or a rewindable IO (the IO is consumed
      # and closed, consistent with SmarterCSV::Reader semantics).
      #
      # Raises ColumnIdentityConflict when the file's physical layout does not
      # match the contract version; IdentifierTypeError / ValueTypeError when
      # individual values conflict with their column's declared type.
      def receive(contract, input, batch_seq:, col_sep: ',', row_sep: "\n", quote_char: '"')
        if input.respond_to?(:gets)
          header_line = Stream.read_header_line(input, row_sep)
          raw_headers = Stream.split_headers(header_line, col_sep: col_sep, row_sep: row_sep, quote_char: quote_char)
          columns = contract.resolve(raw_headers)
          input.rewind
          rows = read_rows(input, contract, columns, col_sep, row_sep, quote_char)
        else
          header_line = File.open(input, 'r:utf-8') { |file| Stream.read_header_line(file, row_sep) }
          raw_headers = Stream.split_headers(header_line, col_sep: col_sep, row_sep: row_sep, quote_char: quote_char)
          columns = contract.resolve(raw_headers)
          rows = read_rows(input, contract, columns, col_sep, row_sep, quote_char)
        end
        Batch.new(contract: contract, batch_seq: batch_seq, rows: rows, source_headers: raw_headers)
      end

      # Receive an in-memory batch: an Array of Hashes keyed by column id
      # (Symbol or String keys). Values must already carry the right shape —
      # a numeric where a literal identifier is declared raises
      # IdentifierTypeError instead of silently accepting the loss.
      def receive_rows(contract, hashes, batch_seq:)
        rows = hashes.map { |hash| cast_row(contract, hash) }
        Batch.new(contract: contract, batch_seq: batch_seq, rows: rows)
      end

      private

      def read_rows(input, contract, columns, col_sep, row_sep, quote_char)
        rows = []
        Stream.each_row(input, keys: columns.map(&:id), col_sep: col_sep, row_sep: row_sep, quote_char: quote_char) do |raw|
          rows << cast_row(contract, raw)
        end
        rows
      end

      def cast_row(contract, hash)
        contract.columns.each_with_object({}) do |column, out|
          value =
            if hash.key?(column.id)
              hash[column.id]
            elsif hash.key?(column.id.to_s)
              hash[column.id.to_s]
            end
          out[column.id] = Typing.cast(column, value)
        end
      end
    end
  end
end
