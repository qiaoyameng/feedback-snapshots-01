# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # Low-level CSV streaming helpers shared by the Receiver and the Archive.
    # All reading goes through SmarterCSV itself with numeric conversion
    # disabled, so raw field strings reach the ledger's typing layer
    # unmodified — the ledger, not the parser, decides what is a number.
    module Stream
      # Suffix used to disambiguate duplicate headers internally. NUL cannot
      # appear in a real header name, so stripping it is unambiguous.
      DUP_SUFFIX = "\x00"
      STRIP_DUP_SUFFIX = /\x00\d+\z/.freeze

      module_function

      # Reads the physical header line from a rewindable IO positioned at the
      # start. Strips a UTF-8 BOM if present. Raises EmptyFileError for empty
      # input. The IO is left positioned after the header line — callers
      # typically rewind before the main pass.
      def read_header_line(io, row_sep)
        line = io.gets(row_sep)
        raise SmarterCSV::EmptyFileError, 'Empty CSV file' if line.nil?

        # Byte-level BOM check: works for any string encoding.
        if line.bytesize >= 3 && line.getbyte(0) == 0xEF && line.getbyte(1) == 0xBB && line.getbyte(2) == 0xBF
          line = line.byteslice(3..)
        end
        line
      end

      # Splits a raw header line into physical header names (in order),
      # preserving duplicates exactly as they appear.
      def split_headers(header_line, col_sep:, row_sep:, quote_char:)
        reader = SmarterCSV::Reader.new(
          StringIO.new(header_line),
          col_sep: col_sep,
          row_sep: row_sep,
          quote_char: quote_char,
          keep_original_headers: true,
          convert_values_to_numeric: false,
          duplicate_header_suffix: DUP_SUFFIX,
          verbose: :quiet
        )
        reader.process
        reader.headers.map { |header| header.to_s.sub(STRIP_DUP_SUFFIX, '') }
      end

      # Streams data rows of a CSV input as hashes keyed by `keys` (one key
      # per physical column, in order). Values are raw strings — no numeric
      # conversion, no removal of empty values.
      #
      # Note: consistent with SmarterCSV::Reader semantics, the input is
      # closed after the pass.
      def each_row(input, keys:, col_sep:, row_sep:, quote_char:)
        options = {
          col_sep: col_sep,
          row_sep: row_sep,
          quote_char: quote_char,
          headers_in_file: true,
          user_provided_headers: keys,
          convert_values_to_numeric: false,
          remove_empty_values: false,
          remove_empty_hashes: false,
          strip_whitespace: true,
          verbose: :quiet,
        }
        SmarterCSV.each(input, options) { |hash| yield hash }
      end
    end
  end
end
