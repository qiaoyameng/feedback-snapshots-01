# frozen_string_literal: true

require_relative "errors"
require_relative "page"
require_relative "record"
require_relative "reconciliation"
require_relative "record_parser"
require_relative "scanner"

class CSV
  module Archive
    # Reads one or more scrolls, carrying confirmed state across them.
    #
    # Options:
    # - +headers+: column names for the scroll, or +:first_row+ to read them
    #   from the first record.
    # - +types+: field type by index or by header, e.g.
    #   <tt>["identifier", "text", "integer"]</tt>.
    # - +identity+: header of the identifier field.
    # - +window+: maximum number of bytes to feed at a time; incomplete tails
    #   simply remain pending.
    class Reader
      attr_reader :headers
      attr_reader :types
      attr_reader :identity_header
      attr_reader :column_separator
      attr_reader :quote_character
      attr_reader :record_separator
      attr_reader :offset
      attr_reader :line_number
      attr_reader :last_receipt
      attr_reader :last_record

      def initialize(headers: nil, types: nil, identity: nil,
                     column_separator: ",", quote_character: '"',
                     record_separator: :auto, window: nil, skip_blanks: false,
                     emit_headers: false)
        @headers = normalize_headers(headers)
        @headers_pending = (@headers == :first_row)
        @identity_header = identity
        @types = types
        @column_separator = column_separator.to_s
        @quote_character = quote_character.to_s
        @record_separator = record_separator
        @record_separator = "\n" if @record_separator == :auto
        @window = window
        @skip_blanks = skip_blanks
        @emit_headers = emit_headers
        @offset = 0
        @line_number = 1
        @last_receipt = nil
        @last_record = nil
        @records = []
        @header = nil
        @header_names = @headers.is_a?(Array) ? @headers : []
        @parser = build_parser(nil)
        @scanner = build_scanner
        @scanner.record_parser = @parser
        @source_encoding = Encoding::UTF_8
        @seen_receipts = {}
        @header_record = nil
        @skipped = 0
      end

      def scanner
        @scanner
      end

      # Appends bytes.
      def <<(data)
        feed(data)
        self
      end
      alias_method :feed, :<<

      def feed(data)
        data = data.to_s
        @source_encoding = data.encoding
        if @window and data.bytesize > @window
          data.scan(/.{1,#{@window}}/m) {|chunk| @scanner.feed(chunk.to_s.b)}
        else
          @scanner.feed(data)
        end
        self
      end

      # Completes the pending record using a continuation page.
      def continue(page)
        page = Page.new(page) unless page.is_a?(Page)
        @scanner.continue(page)
        self
      end
      alias_method :resume, :continue

      def verify(page)
        page = Page.new(page) unless page.is_a?(Page)
        @scanner.verify(page)
      end

      def pending?
        @scanner.pending?
      end

      def pending
        @scanner.pending
      end

      def next_record
        loop do
          shifted = @scanner.shift_with_metadata
          return nil unless shifted
          parsed = parse_shifted(shifted)
          return parsed unless parsed == :skip
        end
      end
      alias_method :shift, :next_record

      def records
        drain
        @records
      end
      alias_method :to_a, :records
      alias_method :read, :records

      def each
        return to_enum(__method__) unless block_given?
        drain {|record| yield record}
        self
      end

      def reconciliation
        @records.collect {|record| Reconciliation.for(record)}
      end

      def checkpoint
        @scanner.checkpoint
      end

      def confirmed?(receipt)
        @seen_receipts.key?(receipt)
      end

      def source_range_for(receipt)
        record = @seen_receipts[receipt]
        record && record.byte_range
      end

      def line_number_for(receipt)
        record = @seen_receipts[receipt]
        record && record.line_number
      end

      def multiline_records
        @records.select(&:multiline?)
      end

      def finish
        raise @scanner.incomplete_error if @scanner.pending?
        self
      end
      alias_method :eof!, :finish

      attr_reader :source_encoding

      def header_record
        @header_record
      end

      def unconfirmed_bytes
        @scanner.buffer_bytes
      end

      private
      def drain
        loop do
          record = next_record
          break unless record
          yield record if block_given?
        end
      end

      def parse_shifted(shifted)
        if @headers_pending
          @header = @parser.parse(
            shifted.raw,
            offset: shifted.offset,
            line_number: shifted.line_number,
            header: true,
          )
          @header_names = @header.fields.collect {|field| field.value}
          @headers_pending = false
          @parser = build_parser(@header_names)
          @scanner.record_parser = @parser
          @header_record = @header
          if @emit_headers
            confirmed_record(@header)
            return @header
          end
          @skipped += 1
          return :skip
        end

        record = @parser.parse(
          shifted.raw,
          offset: shifted.offset,
          line_number: shifted.line_number,
          headers: @header_names,
          types: expanded_types,
          identity_index: identity_index,
          encoding: @source_encoding,
        )

        if @skip_blanks and record.fields.size == 1 and record.fields[0].blank?
          @skipped += 1
          return :skip
        end

        confirmed_record(record)
        record
      end

      def confirmed_record(record)
        @last_receipt = record.receipt
        @last_record = record
        @offset = record.end_offset
        @line_number = record.end_line_number
        @scanner.confirmed(record.receipt, identity: record.identity)
        @seen_receipts[record.receipt] = record
        @records << record
      end

      def identity_index
        return nil unless @identity_header
        @header_names.index(@identity_header)
      end

      def build_scanner
        Scanner.new(
          column_separator: @column_separator,
          quote_character: @quote_character,
          record_separator: @record_separator,
        )
      end

      def build_parser(headers)
        RecordParser.new(
          column_separator: @column_separator,
          quote_character: @quote_character,
          record_separator: @record_separator,
        )
      end

      def normalize_headers(headers)
        case headers
        when :first_row, nil
          headers
        when String
          [:first_row, headers]
        else
          headers
        end
      end

      def expanded_types
        return nil if @types.nil?
        if @types.is_a?(Array)
          @types.collect {|type| type && type.to_sym}
        else
          @header_names.each_with_index.collect do |name, index|
            value = @types[index] if @types.key?(index)
            value ||= @types[name] if name
            value ||= @types[name.to_sym] if name
            value && value.to_sym
          end
        end
      end
    end
  end
end
