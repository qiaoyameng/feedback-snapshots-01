# frozen_string_literal: true

require_relative "field"
require_relative "record"

class CSV
  module Archive
    # Decodes one raw record into fields while keeping each field's exact
    # source span and actual quoting.
    class RecordParser
      attr_reader :column_separator
      attr_reader :quote_character
      attr_reader :record_separator

      def initialize(column_separator: ",", quote_character: '"',
                     record_separator: :auto)
        @column_separator = column_separator.to_s.b
        @quote_character = quote_character.to_s.b
        @record_separator = normalize_record_separator(record_separator)
      end

      def parse(raw, offset:, line_number:, headers: nil, types: nil,
                identity: nil, identity_index: nil, page_receipts: [],
                header: false, encoding: nil)
        @identity_index = identity_index
        raw = raw.to_s.dup.force_encoding(Encoding::BINARY)
        body = strip_record_separator(raw)

        fields = []
        spans = split_fields(body)
        spans.each_with_index do |span, index|
          text = body.byteslice(span[:start], span[:length]) || "".b
          name = headers ? headers[index] : nil
          declared = declared_type(types, index, name)
          value, type = decode(text, declared)
          value = value.force_encoding(encoding) if encoding and value.is_a?(String)
          fields << Field.new(
            index: index,
            name: name,
            raw: encoding ? text.force_encoding(encoding) : text,
            value: value,
            type: type,
            offset: offset + span[:start],
            bytesize: span[:length],
            quoted: span[:quoted],
          )
        end

        identity ||= extract_identity(fields)

        Record.new(
          fields: fields,
          identity: identity,
          line_number: line_number,
          end_line_number: end_line_number(raw, line_number),
          offset: offset,
          end_offset: offset + raw.bytesize,
          raw: raw,
          page_receipts: page_receipts,
          header: header,
        )
      end

      private
      def end_line_number(raw, start_line)
        breaks = raw.scan(/\r\n|\n|\r/).size
        breaks -= 1 if raw.end_with?("\n") or raw.end_with?("\r")
        start_line + breaks
      end

      def normalize_record_separator(separator)
        return :auto if separator == :auto or separator.nil?
        separator.to_s.b
      end

      def strip_record_separator(raw)
        return raw if @record_separator == ""
        if @record_separator == :auto
          if raw.end_with?("\r\n")
            raw.byteslice(0, raw.bytesize - 2)
          elsif raw.end_with?("\n") or raw.end_with?("\r")
            raw.byteslice(0, raw.bytesize - 1)
          else
            raw
          end
        elsif raw.end_with?(@record_separator)
          raw.byteslice(0, raw.bytesize - @record_separator.bytesize)
        else
          raw
        end
      end

      def split_fields(body)
        spans = []
        cursor = 0
        size = body.bytesize
        loop do
          spans << next_span(body, cursor, size)
          cursor = spans.last[:next_offset]
          break if cursor > size
        end
        spans
      end

      def next_span(body, from, size)
        if from >= size
          return {start: from, length: 0, next_offset: size + 1, quoted: false}
        end

        if quoted_at?(body, from)
          scan_quoted(body, from, size)
        else
          scan_unquoted(body, from, size)
        end
      end

      def quoted_at?(body, from)
        return false if @quote_character.empty?
        body.byteslice(from, @quote_character.bytesize) == @quote_character
      end

      def scan_unquoted(body, from, size)
        index = body.index(@column_separator, from) if !@column_separator.empty?
        if index
          {start: from, length: index - from,
           next_offset: index + @column_separator.bytesize, quoted: false}
        else
          {start: from, length: size - from, next_offset: size + 1, quoted: false}
        end
      end

      def scan_quoted(body, from, size)
        cursor = from + @quote_character.bytesize
        while cursor < size
          if body.byteslice(cursor, @quote_character.bytesize) == @quote_character
            doubled = body.byteslice(cursor + @quote_character.bytesize,
                                     @quote_character.bytesize) == @quote_character
            if doubled
              cursor += @quote_character.bytesize * 2
              next
            end
            closing = cursor + @quote_character.bytesize
            if closing > size
              break
            end
            if closing == size
              return {start: from, length: closing - from, next_offset: size + 1,
                      quoted: true}
            end
            if !@column_separator.empty? and
               body.byteslice(closing, @column_separator.bytesize) == @column_separator
              return {start: from, length: closing - from,
                      next_offset: closing + @column_separator.bytesize,
                      quoted: true}
            end
            cursor = closing
          else
            cursor += 1
          end
        end
        {start: from, length: size - from, next_offset: size + 1, quoted: true}
      end

      def decode(text, declared)
        quoted = quoted_at?(text, 0)
        value =
          if quoted
            inner = text.byteslice(@quote_character.bytesize,
                                   text.bytesize - @quote_character.bytesize * 2)
            inner = inner || "".b
            inner.gsub(@quote_character + @quote_character, @quote_character)
          elsif text.empty?
            nil
          else
            text
          end

        type = resolve_type(value, declared, quoted)
        case type
        when :integer
          if value && value.match?(/\A-?[0-9]+\z/)
            value = Integer(value, 10)
          end
        end
        [value, type]
      end

      def resolve_type(value, declared, quoted)
        if declared
          case declared.to_sym
          when :identifier, :string, :code then :identifier
          when :integer, :count then :integer
          when :text, :note then :text
          else declared.to_sym
          end
        elsif quoted
          :identifier
        elsif value.nil?
          nil
        elsif value.is_a?(String) and value.match?(/\A-?[0-9]+\z/)
          :integer
        else
          :text
        end
      end

      def declared_type(types, index, name)
        return nil if types.nil?
        case types
        when Array
          types[index]
        else
          types[index] || (name && types[name])
        end
      end

      def extract_identity(fields)
        if @identity_index
          field = fields[@identity_index]
          return field && field.value
        end
        field = fields.find {|candidate| candidate.type == :identifier}
        field && field.value
      end
    end
  end
end
