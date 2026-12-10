# frozen_string_literal: true

require_relative "errors"
require_relative "page"
require_relative "record_parser"

class CSV
  module Archive
    # Incremental tokenizer over the raw bytes of a scroll.
    #
    # The scanner works from the physical text. A record whose quoted field
    # has not been closed by the available bytes stays pending. A continuation
    # page must start exactly at the confirmed boundary. Its optional prefix is
    # checked against the bytes already received at the boundary; a page that
    # only looks similar is rejected with the original scroll position and
    # line.
    class Scanner
      Shifted = Struct.new(:raw, :offset, :line_number, :end_line_number,
                           keyword_init: true)

      attr_reader :column_separator
      attr_reader :quote_character
      attr_reader :record_separator
      attr_reader :offset
      attr_reader :line_number
      attr_reader :last_boundary

      def initialize(column_separator: ",", quote_character: '"',
                     record_separator: :auto)
        @column_separator = column_separator.to_s.b
        @quote_character = quote_character.to_s.b
        @record_separator = normalize_record_separator(record_separator)
        @buffer = String.new(encoding: Encoding::BINARY)
        @offset = 0
        @line_number = 1
        @last_boundary = 0
        @pending = nil
        @boundary_tail = "".b
        @last_receipt = nil
        @last_identity = nil
        @record_count = 0
        @record_parser = build_record_parser
      end

      attr_accessor :record_parser

      def buffer_bytes
        @buffer
      end

      def feed(data)
        @buffer << data.to_s.dup.force_encoding(Encoding::BINARY)
        self
      end



      def checkpoint
        Checkpoint.new(
          offset: @offset,
          line_number: @line_number,
          receipt: @last_receipt,
          last_receipt: @last_receipt,
          identity: @last_identity,
          record_count: @record_count,
        )
      end

      def confirmed(receipt, identity: nil)
        @last_receipt = receipt
        @last_identity = identity
        @record_count += 1
      end

      def pending?
        mark_pending if @pending.nil? and !@buffer.empty?
        !@pending.nil?
      end

      def pending
        pending?
        @pending
      end

      # Moves one complete record out of the buffer.
      def shift
        shifted = shift_with_metadata
        shifted && shifted.raw
      end

      def shift_with_metadata
        boundary = find_record_boundary
        unless boundary
          mark_pending
          return nil
        end

        raw = @buffer.byteslice(0, boundary[:end])
        start_offset = @offset
        start_line = @line_number
        line_breaks = line_break_count(raw)
        @offset += raw.bytesize
        @line_number += line_breaks
        @last_boundary = @offset
        @boundary_tail = keep_tail(raw)
        @buffer = @buffer.byteslice(raw.bytesize, @buffer.bytesize - raw.bytesize).to_s
        Shifted.new(raw: raw,
                    offset: start_offset,
                    line_number: start_line,
                    end_line_number: start_line + line_breaks)
      end

      # Completes the pending record from a continuation page.
      def continue(page)
        verify(page)
        data = page.data.to_s.dup.force_encoding(Encoding::BINARY)
        if data.start_with?(@pending.head)
          @buffer = data
        else
          @buffer = @pending.head + data
        end
        @boundary_tail = keep_tail(@buffer)
        @pending = nil
        true
      end

      # Validates a page without consuming it.
      def verify(page)
        pending? unless @pending
        unless @pending
          raise MismatchError.new(
            "No pending record to continue",
            offset: page.offset.nil? ? @offset : page.offset,
            line_number: @line_number,
          )
        end

        offset = page.offset
        if offset.nil?
          raise MismatchError.new(
            "Continuation page does not declare an original position",
            offset: @pending.offset,
            line_number: @pending.line_number,
          )
        end

        if offset != @pending.offset
          raise MismatchError.new(
            "Continuation page does not start at the confirmed boundary " \
            "<#{@pending.offset}>",
            offset: offset,
            line_number: @pending.line_number,
          )
        end

        if page.prefix and !prefix_matches?(page.prefix, offset)
          raise MismatchError.new(
            "Continuation page has a prefix that does not match the " \
            "original scroll at <#{offset}>",
            offset: offset,
            line_number: @pending.line_number,
          )
        end
        true
      end

      def incomplete_error
        pending? unless @pending
        IncompleteRecordError.new(
          "Unclosed quoted field at the end of the scroll",
          offset: @pending ? @pending.offset : @offset,
          line_number: @pending ? @pending.line_number : @line_number,
        )
      end

      private
      def build_record_parser
        RecordParser.new(
          column_separator: @column_separator,
          quote_character: @quote_character,
          record_separator: @record_separator,
        )
      end

      def mark_pending
        return if @buffer.empty? or @pending
        @pending = Pending.new(@offset, @line_number, @buffer)
      end

      def prefix_matches?(prefix, _offset)
        prefix = prefix.to_s.b
        return true if prefix.empty?
        received = @boundary_tail + @pending.head
        received.end_with?(prefix)
      end

      def find_record_boundary
        return nil if @quote_character.empty?
        quote_byte = @quote_character.ord
        in_quotes = false
        at_field_start = true
        i = 0
        size = @buffer.bytesize
        while i < size
          byte = @buffer.getbyte(i)
          if in_quotes
            if byte == quote_byte
              if @buffer.getbyte(i + 1) == quote_byte
                i += 2
                next
              else
                in_quotes = false
              end
            end
            i += 1
            next
          end

          if at_field_start and byte == quote_byte
            in_quotes = true
            i += 1
            next
          end

          if separator_at?(i)
            at_field_start = true
            i += @column_separator.bytesize
            next
          end

          if record_end_at?(i)
            size_of_break = record_end_size_at(i)
            start_of_break = i + 1 - size_of_break
            return {end: i + 1, start_of_break: start_of_break}
          end

          at_field_start = false
          i += 1
        end
        nil
      end

      def separator_at?(i)
        return false if @column_separator.empty?
        @buffer.byteslice(i, @column_separator.bytesize) == @column_separator
      end

      def record_end_at?(i)
        case @record_separator
        when :auto, "\n"
          @buffer.getbyte(i) == 10
        when "\r\n"
          @buffer.getbyte(i) == 13 and @buffer.getbyte(i + 1) == 10
        when "\r"
          @buffer.getbyte(i) == 13 and @buffer.getbyte(i + 1) != 10
        else
          sequence_at?(i, @record_separator)
        end
      end

      def sequence_at?(i, sequence)
        @buffer.byteslice(i, sequence.bytesize) == sequence
      end

      def record_end_size_at(i)
        case @record_separator
        when :auto
          @buffer.getbyte(i - 1) == 13 ? 2 : 1
        when "\r\n"
          2
        when "\r"
          1
        else
          1
        end
      end

      def line_break_count(raw)
        raw.scan(/\r\n|\n|\r/).size
      end

      def keep_tail(raw)
        start = [raw.bytesize - 32, 0].max
        raw.byteslice(start, raw.bytesize - start) || "".b
      end

      def normalize_record_separator(separator)
        return :auto if separator == :auto or separator.nil?
        separator = separator.to_s.b
        return :auto if separator.empty?
        separator
      end
    end

    # The open tail of a record whose quoted field has not been closed.
    class Pending
      attr_reader :offset
      attr_reader :line_number
      attr_reader :head

      def initialize(offset, line_number, partial)
        @offset = offset
        @line_number = line_number
        @head = partial.to_s.b
      end

      def known_bytes
        @head
      end

      def inspect
        "#<#{self.class} offset=#{@offset} line_number=#{@line_number}>"
      end
    end
  end
end
