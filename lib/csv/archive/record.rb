# frozen_string_literal: true

require_relative "field"
require_relative "receipt"

class CSV
  module Archive
    # A fully received archive record with its source bookkeeping.
    #
    # Kept for reconciliation:
    # - +line_number+ / +end_line_number+: physical source lines.
    # - +offset+ / +end_offset+: exact byte range of the source record.
    # - +raw+: the exact source bytes of the record.
    # - +fields+: each field's type, value, raw text and quoting.
    # - +receipt+: content digest used to suppress duplicate confirmations.
    class Record
      attr_reader :row
      attr_reader :fields
      attr_reader :identity
      attr_reader :line_number
      attr_reader :end_line_number
      attr_reader :offset
      attr_reader :end_offset
      attr_reader :raw
      attr_reader :receipt
      attr_reader :page_receipts
      attr_reader :header

      def initialize(row: nil, fields: nil, identity: nil, line_number: nil,
                     end_line_number: nil, offset: 0, end_offset: 0, raw: "",
                     receipt: nil, page_receipts: [], header: false)
        @row = row
        @fields = fields || []
        @identity = identity
        @line_number = line_number
        @end_line_number = end_line_number || line_number
        @offset = offset
        @end_offset = end_offset
        @raw = raw
        @receipt = receipt || Receipt.compute(self)
        @page_receipts = page_receipts
        @header = header
      end

      alias_method :lineno, :line_number
      alias_method :position, :offset
      alias_method :source_bytes, :raw

      def header?
        @header
      end

      def byte_range
        @offset...@end_offset
      end

      alias_method :range, :byte_range
      alias_method :source_range, :byte_range

      def types
        @fields.collect(&:type)
      end

      def values
        @fields.collect(&:value)
      end

      def quoted
        @fields.collect(&:quoted?)
      end

      def quoted_fields
        @fields.select(&:quoted?)
      end

      def lines
        @end_line_number - @line_number + 1
      end

      def multiline?
        @end_line_number > @line_number
      end

      def pages
        @page_receipts
      end

      def to_a
        @row ? @row.fields : values
      end

      def to_h
        return @row.to_h if @row
        @fields.each_with_object({}) do |field, hash|
          hash[field.name] = field.value
        end
      end

      def [](key)
        if key.is_a?(Integer)
          field = @fields[key]
          field && field.value
        else
          field = @fields.find {|candidate| candidate.name == key}
          field && field.value
        end
      end

      def field(name_or_index)
        case name_or_index
        when Integer
          @fields[name_or_index]
        else
          @fields.find {|field| field.name == name_or_index}
        end
      end

      def inspect
        "#<#{self.class} identity=#{@identity.inspect} " \
          "lines=#{@line_number}..#{@end_line_number} " \
          "bytes=#{@offset}...#{@end_offset} fields=#{@fields.size}>"
      end
    end
  end
end
