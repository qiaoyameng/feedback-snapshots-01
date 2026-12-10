# frozen_string_literal: true

require "stringio"

class CSV
  module Archive
    # Emits records incrementally, once each confirmed record is complete.
    #
    # Already confirmed records are suppressed by receipt. This is what keeps a
    # reorder or a recovery from sending record A again. Call #poll after each
    # feed to take newly confirmed records; incomplete tails never produce
    # output, they stay pending.
    class Emitter
      attr_reader :reader
      attr_reader :column_order
      attr_reader :output

      def initialize(headers: nil, types: nil, identity: nil,
                     column_order: nil, output: nil, **reader_options)
        @reader = Reader.new(headers: headers, types: types, identity: identity,
                             **reader_options)
        @column_order = column_order
        @output = output
        @emitted = {}
        @records = []
      end

      def feed(data)
        @reader.feed(data)
        poll
      end
      alias_method :<<, :feed

      def continue(page)
        @reader.continue(page)
        poll
      end

      def poll
        emitted_now = []
        loop do
          record = @reader.next_record
          break unless record
          record = @reader.header_record if record == @reader.header_record
          next if record.header? and @column_order.nil?
          next if @emitted.key?(record.receipt)
          @emitted[record.receipt] = record
          @records << record
          @output << serialize(record) if @output
          emitted_now << record
        end
        emitted_now
      end
      alias_method :flush, :poll

      def records
        @records
      end

      def emitted?(receipt)
        @emitted.key?(receipt)
      end

      def reconciliation
        @records.collect {|record| Reconciliation.for(record)}
      end

      def pending?
        @reader.pending?
      end

      def finish
        @reader.finish
        self
      end

      private
      def serialize(record)
        fields = ordered_fields(record)
        fields.collect do |field|
          serialize_field(field)
        end.join(@reader.column_separator) + @reader.record_separator
      end

      def ordered_fields(record)
        return record.fields if @column_order.nil?
        @column_order.collect do |name|
          if name.is_a?(Integer)
            record.fields[name]
          else
            record.fields.find {|field| field.name == name || field.name.to_s == name}
          end
        end.compact
      end

      def serialize_field(field)
        value = field.value
        return "" if value.nil?
        text = value.to_s
        if field.quoted? or field.type == :identifier or needs_quoting?(text)
          quote = @reader.quote_character
          "#{quote}#{text.gsub(quote, quote * 2)}#{quote}"
        else
          text
        end
      end

      def needs_quoting?(text)
        quote = @reader.quote_character
        text.empty? or text.include?(@reader.column_separator) or
          text.include?(quote) or text.include?("\r") or text.include?("\n")
      end
    end

    # Writes archive records using a caller supplied physical column order.
    #
    # The identifier is quoted on output so the old reader can tell the
    # identifier apart from the quantity by the actual quotes, not by leading
    # zeros.
    class Writer
      attr_reader :column_order
      attr_reader :output
      attr_reader :lineno
      attr_reader :headers

      def initialize(output = nil, headers: nil, column_order: nil,
                     column_separator: ",", quote_character: '"',
                     record_separator: "\n")
        @output = output || String.new
        @headers = headers
        @column_order = column_order
        @column_separator = column_separator
        @quote_character = quote_character
        @record_separator = record_separator
        @record_separator = "\n" if @record_separator == :auto
        @lineno = 0
        if @headers and @column_order.nil?
          @column_order = @headers
        end
      end

      def <<(record_or_fields)
        @lineno += 1
        line = serialize(record_or_fields) + @record_separator
        @output << line
        self
      end
      alias_method :append, :<<

      def records
        @lineno
      end

      def write(record)
        self << record
      end

      def string
        @output.respond_to?(:string) ? @output.string : @output.to_s
      end

      private
      def serialize(record_or_fields)
        fields = extract_fields(record_or_fields)
        values = ordered_values(fields)
        values.collect {|field| quote(field)}.join(@column_separator)
      end

      def extract_fields(record_or_fields)
        case record_or_fields
        when Record
          record_or_fields.fields
        when Array
          record_or_fields.each_with_index.collect do |value, index|
            Field.new(index: index, name: @headers && @headers[index], raw: nil,
                      value: value, type: infer_type(value), offset: 0,
                      bytesize: 0, quoted: false)
          end
        else
          raise ArgumentError, "Unsupported record: #{record_or_fields.inspect}"
        end
      end

      def ordered_values(fields)
        return fields if @column_order.nil?
        @column_order.collect do |name|
          if name.is_a?(Integer)
            fields[name]
          else
            fields.find {|field| field.name == name || field.name.to_s == name}
          end
        end.compact
      end

      def infer_type(value)
        value.is_a?(Integer) ? :integer : :text
      end

      def quote(field)
        value = field.value
        return "" if value.nil?
        if field.quoted? or field.type == :identifier or needs_quoting?(value.to_s)
          quote_field(value.to_s)
        else
          value.to_s
        end
      end

      def needs_quoting?(text)
        text.empty? or
          text.include?(@column_separator) or
          text.include?(@quote_character) or
          text.include?("\r") or text.include?("\n")
      end

      def quote_field(text)
        "#{@quote_character}#{text.gsub(@quote_character, @quote_character * 2)}#{@quote_character}"
      end
    end
  end
end
