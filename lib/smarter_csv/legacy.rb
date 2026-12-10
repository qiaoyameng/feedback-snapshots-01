# frozen_string_literal: true

require 'stringio'
require 'smarter_csv/errors'
require 'smarter_csv/parser'

module SmarterCSV
  # Reading and writing for the legacy single-physical-line exchange format.
  #
  # A record is ordinary CSV on the outside. After the CSV layer is removed, every
  # field is decoded with a small, strict escape language:
  #
  #   \\  => a literal backslash
  #   \n  => a line feed
  #   \r  => a carriage return
  #
  # Every other backslash sequence is invalid. Encoding is the canonical inverse:
  # a backslash, LF, and CR always become two characters ("\\", "\n", "\r"). This
  # lets a record contain newlines, backslashes, commas, and quotes while still
  # being emitted as exactly one physical line.
  #
  # Values are kept verbatim by the legacy reader: whitespace is not stripped,
  # empty fields are not removed, and numeric-looking strings (including leading
  # zeros and forms such as "01E3") are not converted.
  module Legacy
    class Error < SmarterCSV::Error; end
    class InvalidEscape < Error
      attr_reader :escape, :byte_offset

      def initialize(message = 'invalid legacy escape sequence', escape: nil, byte_offset: nil)
        super(message)
        @escape = escape
        @byte_offset = byte_offset
      end
    end

    class InvalidEncoding < Error; end
    class UnclosedQuote < SmarterCSV::MalformedCSV; end
    class MalformedRecord < Error; end
    class ColumnCountMismatch < Error; end
    class InputIdentityMismatch < Error; end
    class CheckpointError < Error; end

    module Escape
      BACKSLASH = 92
      LF = 10
      CR = 13
      BYTE_N = 110
      BYTE_R = 114

      module_function

      def decode(value, encoding: nil)
        return value if value.nil?

        bytes = value.b
        target_encoding = encoding || value.encoding
        out = String.new(capacity: bytes.bytesize, encoding: Encoding::BINARY)
        i = 0
        while i < bytes.bytesize
          byte = bytes.getbyte(i)
          if byte == BACKSLASH
            if i + 1 >= bytes.bytesize
              raise InvalidEscape.new(
                "dangling backslash at byte #{i}",
                escape: '\\',
                byte_offset: i
              )
            end

            following = bytes.getbyte(i + 1)
            case following
            when BACKSLASH
              out << BACKSLASH
            when BYTE_N
              out << LF
            when BYTE_R
              out << CR
            else
              sequence = bytes.byteslice(i, 2)
              raise InvalidEscape.new(
                "invalid legacy escape sequence #{sequence.inspect} at byte #{i}",
                escape: sequence,
                byte_offset: i
              )
            end
            i += 2
          else
            out << byte
            i += 1
          end
        end

        out.force_encoding(target_encoding)
      end

      def encode(value)
        return value if value.nil?

        value.to_s.gsub(/[\\\r\n]/) do |char|
          case char
          when '\\' then '\\\\'
          when "\n" then '\\n'
          when "\r" then '\\r'
          end
        end
      end
    end

    # A small adapter so both parser implementations can be exercised by the
    # same streaming reader without touching Reader's public state.
    class OuterParser
      include SmarterCSV::Parser

      def initialize(options)
        @quote_char = options.fetch(:quote_char)
        @doubled_quote_chars = @quote_char * 2
        @acceleration = options.fetch(:acceleration)
        @native_available = !!SmarterCSV::Parser.respond_to?(:parse_csv_line_c)
      end

      def parse(line, options)
        has_quotes = line.include?(options.fetch(:quote_char))
        if @acceleration && @native_available
          SmarterCSV::Parser.parse_csv_line_c(
            line,
            options.fetch(:col_sep),
            options.fetch(:quote_char),
            nil,
            has_quotes,
            options.fetch(:strip_whitespace),
            false,
            options.fetch(:quote_boundary) == :standard,
            options.fetch(:row_sep)
          )
        else
          parse_csv_line_ruby(line, options, nil, has_quotes)
        end
      end
    end

    # Splits an arbitrary byte stream into complete physical records. Quoted
    # fields may contain row separators, so a row separator alone does not end
    # a record until the outer quote state is balanced.
    class RecordSplitter
      Span = Struct.new(:raw, :start_byte, :end_byte, :start_line, :end_line, keyword_init: true)

      attr_reader :consumed_bytes

      def initialize(options)
        @row_sep = options.fetch(:row_sep).b.freeze
        @col_sep = options.fetch(:col_sep).b.freeze
        @quote_char = options.fetch(:quote_char).b.freeze
        @quote_byte = @quote_char.getbyte(0)
        @strip_whitespace = options.fetch(:strip_whitespace)
        @quote_boundary = options.fetch(:quote_boundary)

        reset_state!
      end

      def reset_state!
        @buffer = String.new(encoding: Encoding::BINARY)
        @buf_base = 0
        @scan_index = 0
        @in_quotes = false
        @field_started = false
        @consumed_bytes = 0
        @line_number = 1
      end

      def rebase(byte_offset, line_number)
        reset_state!
        @consumed_bytes = byte_offset
        @line_number = line_number
      end

      def feed(chunk)
        @buffer << chunk.b
        spans = []

        loop do
          boundary = find_boundary
          break if boundary.nil?

          raw = @buffer.byteslice(@buf_base, boundary - @buf_base)
          span = build_span(raw, boundary - @buf_base)
          spans << span

          @consumed_bytes += raw.bytesize
          @line_number += count_separators(raw)
          @buf_base = boundary
          reset_record_state!
        end

        if @buf_base.positive?
          @buffer = @buffer.byteslice(@buf_base..-1) || String.new(encoding: Encoding::BINARY)
          @scan_index -= @buf_base
          @buf_base = 0
        end

        spans
      end

      def pending
        size = @buffer.bytesize - @buf_base
        return nil if size <= 0

        pending_raw = @buffer.byteslice(@buf_base, size)
        Span.new(
          raw: pending_raw,
          start_byte: @consumed_bytes,
          end_byte: @consumed_bytes + size,
          start_line: @line_number,
          end_line: @line_number + physical_line_span(pending_raw)
        )
      end

      def pending_bytesize
        @buffer.bytesize - @buf_base
      end

      def pending_in_quotes?
        @in_quotes
      end

      def pending_start_line
        @line_number
      end

      def pending_end_line
        pending_raw = @buffer.byteslice(@buf_base..-1) || ''
        @line_number + physical_line_span(pending_raw)
      end

      def consume_pending!
        size = @buffer.bytesize - @buf_base
        return if size <= 0

        raw = @buffer.byteslice(@buf_base, size)
        @consumed_bytes += raw.bytesize
        @line_number += count_separators(raw)
        @buffer = String.new(encoding: Encoding::BINARY)
        @buf_base = 0
        @scan_index = 0
        @in_quotes = false
        @field_started = false
      end

      private

      def reset_record_state!
        @in_quotes = false
        @field_started = false
      end

      def build_span(raw, length)
        Span.new(
          raw: raw,
          start_byte: @consumed_bytes,
          end_byte: @consumed_bytes + length,
          start_line: @line_number,
          end_line: @line_number + physical_line_span(raw)
        )
      end

      def physical_line_span(raw)
        separators = count_separators(raw)
        separators -= 1 if raw.end_with?(@row_sep)
        [separators, 0].max
      end

      def count_separators(raw)
        count = 0
        index = 0
        while (found = raw.b.index(@row_sep, index))
          count += 1
          index = found + @row_sep.bytesize
        end
        count
      end

      def find_boundary
        bytes = @buffer
        size = bytes.bytesize
        i = @scan_index
        return stop_at(i) if i >= size

        while i < size
          if @in_quotes
            if bytes.getbyte(i) == @quote_byte
              if @quote_boundary == :legacy
                @in_quotes = false
                @field_started = true
                i += 1
                next
              end

              return stop_at(i) if i + 1 >= size

              following = bytes.getbyte(i + 1)
              if following == @quote_byte
                return stop_at(i) if i + 2 >= size

                i += 2
                next
              end

              if delimiter_at?(bytes, i + 1)
                @in_quotes = false
                @field_started = true
                i += 1
                next
              end

              i += 1
              next
            end

            i += 1
            next
          end

          byte = bytes.getbyte(i)

          if byte == @quote_byte
            if @quote_boundary == :legacy
              @in_quotes = !@in_quotes
            elsif !@field_started
              @in_quotes = true
              @field_started = true
            end
            i += 1
            next
          end

          return stop_at(i) if partial_separator_at_end?(bytes, i, @row_sep)

          if starts_with?(bytes, i, @row_sep)
            @scan_index = i + @row_sep.bytesize
            return i + @row_sep.bytesize
          end

          return stop_at(i) if partial_separator_at_end?(bytes, i, @col_sep)

          if starts_with?(bytes, i, @col_sep)
            @field_started = false
            i += @col_sep.bytesize
            next
          end

          unless @strip_whitespace && whitespace_byte?(byte)
            @field_started = true
          end
          i += 1
        end

        stop_at(size)
      end

      def stop_at(index)
        @scan_index = index
        nil
      end

      def starts_with?(bytes, index, needle)
        needle_size = needle.bytesize
        return false if index + needle_size > bytes.bytesize

        bytes.byteslice(index, needle_size) == needle
      end

      def partial_separator_at_end?(bytes, index, needle)
        needle_size = needle.bytesize
        available = bytes.bytesize - index
        return false if available >= needle_size || available <= 0

        bytes.byteslice(index, available) == needle.byteslice(0, available)
      end

      def delimiter_at?(bytes, index)
        return true if index >= bytes.bytesize
        return true if starts_with?(bytes, index, @col_sep)
        return true if starts_with?(bytes, index, @row_sep)
        return true if partial_separator_at_end?(bytes, index, @col_sep) ||
                       partial_separator_at_end?(bytes, index, @row_sep)

        false
      end

      def whitespace_byte?(byte)
        byte == 32 || byte == 9
      end
    end

    class SourceRange
      attr_reader :start_byte, :end_byte, :start_line, :end_line, :input_identity

      def initialize(span, input_identity: nil)
        @start_byte = span.start_byte
        @end_byte = span.end_byte
        @start_line = span.start_line
        @end_line = span.end_line
        @input_identity = input_identity
      end

      def byte_range
        start_byte...end_byte
      end

      def line_range
        start_line..end_line
      end

      def to_h
        {
          start_byte: start_byte,
          end_byte: end_byte,
          start_line: start_line,
          end_line: end_line,
          byte_range: byte_range,
          line_range: line_range,
          input_identity: input_identity
        }
      end

      def physical_range
        to_h
      end
      alias range physical_range

      def [](key)
        to_h[key]
      end
    end

    class Record
      attr_reader :fields, :raw, :source_range, :sequence, :headers, :input_identity

      def initialize(fields:, raw:, source_range:, sequence:, headers: nil, input_identity: nil)
        @fields = fields
        @raw = raw
        @source_range = source_range
        @sequence = sequence
        @headers = headers
        @input_identity = input_identity
      end

      def values
        fields
      end

      alias to_a values
      alias decoded values

      def number
        sequence + 1
      end

      alias record_number number

      def start_byte
        source_range.start_byte
      end

      def end_byte
        source_range.end_byte
      end

      def start_line
        source_range.start_line
      end

      def end_line
        source_range.end_line
      end

      def byte_range
        source_range.byte_range
      end

      def line_range
        source_range.line_range
      end

      def physical_range
        source_range.to_h
      end
      alias range physical_range

      def to_h
        return fields unless headers

        headers.each_with_index.each_with_object({}) do |(header, index), hash|
          hash[header] = fields[index]
        end
      end

      def [](key)
        if key.is_a?(Integer)
          fields[key]
        elsif headers
          index = headers.index(key) || headers.index(key.to_s)
          fields[index] if index
        end
      end

      def canonical_line(writer_options = {})
        Writer.render_fields(fields, writer_options)
      end

      alias to_s canonical_line
    end

    class Rejection
      attr_reader :reason, :error, :raw, :source_range, :fields, :sequence, :input_identity
      attr_reader :field_index, :escape_offset

      def initialize(reason:, error:, raw:, source_range:, sequence:, fields: nil,
                     input_identity: nil, field_index: nil, escape_offset: nil)
        @reason = reason
        @error = error
        @raw = raw
        @source_range = source_range
        @fields = fields
        @sequence = sequence
        @input_identity = input_identity
        @field_index = field_index
        @escape_offset = escape_offset
      end

      def number
        sequence + 1
      end

      alias record_number number

      def message
        error.respond_to?(:message) ? error.message : error.to_s
      end

      alias error_message message

      def error_class
        error.class
      end

      def start_byte
        source_range.start_byte
      end

      def end_byte
        source_range.end_byte
      end

      def start_line
        source_range.start_line
      end

      def end_line
        source_range.end_line
      end

      def byte_range
        source_range.byte_range
      end

      def line_range
        source_range.line_range
      end

      def physical_range
        source_range.to_h
      end
      alias range physical_range

      def to_h
        {
          reason: reason,
          error_class: error_class,
          error_message: message,
          raw: raw,
          source_range: source_range.to_h,
          fields: fields,
          sequence: sequence,
          field_index: field_index,
          escape_offset: escape_offset,
          input_identity: input_identity
        }
      end
    end

    class Reader
      include Enumerable

      DEFAULT_OPTIONS = {
        acceleration: true,
        allow_extra_columns: true,
        chunk_size: 16_384,
        col_sep: ',',
        collect_rejections: true,
        columns: nil,
        emit_final_record: true,
        encoding: 'UTF-8',
        headers: nil,
        input_identity: nil,
        on_reject: nil,
        quote_boundary: :standard,
        quote_char: '"',
        row_sep: "\r\n",
        source_position: nil,
        strip_whitespace: false,
      }.freeze

      attr_reader :options, :rejections, :input_identity, :input

      def initialize(input, given_options = {})
        @input = input
        @options = DEFAULT_OPTIONS.merge(given_options)
        validate_options!
        @encoding = Encoding.find(@options.fetch(:encoding))
        @headers = @options[:headers]&.dup
        @expected_columns = resolve_expected_columns
        @input_identity = resolve_input_identity
        @on_reject = @options[:on_reject]
        @rejections = []
        @next_sequence = 0
        @next_record_number = 0
        @finished = false
        @skip_to = nil
        @skip_line = nil
        @pending_spans = []

        parser_options = {
          col_sep: @options[:col_sep],
          quote_char: @options[:quote_char],
          row_sep: @options[:row_sep],
          strip_whitespace: @options[:strip_whitespace],
          quote_escaping: :double_quotes,
          quote_boundary: @options[:quote_boundary],
          acceleration: @options[:acceleration],
        }
        @parsed_options = parser_options
        @outer_parser = OuterParser.new(parser_options)
        @splitter = RecordSplitter.new(@options)
        @source_position = @options[:source_position]
      end

      def each
        return enum_for(:each) unless block_given?

        run_source { |event| yield event }
        self
      end

      def each_event
        return enum_for(:each_event) unless block_given?

        run_source { |event| yield event }
        self
      end

      alias each_record each

      def read_all
        records = []
        each { |record| records << record }
        records
      end

      alias to_a read_all

      def feed(chunk)
        return [] if @finished || chunk.nil? || chunk.empty?

        @pending_spans.concat(@splitter.feed(chunk))
        records = []
        emit_pending { |record| records << record }
        records
      end

      alias push feed
      alias << feed

      def finish
        return [] if @finished

        @finished = true
        records = []
        emit_pending { |record| records << record }
        span = @splitter.pending
        if span
          @pending_spans << span
          @splitter.consume_pending!
          emit_pending(final: true) { |record| records << record }
        end
        records
      end

      alias close finish

      def checkpoint
        first_pending = @pending_spans.first || @splitter.pending
        {
          format: :legacy_csv,
          input_identity: @input_identity,
          byte_offset: first_pending ? first_pending.start_byte : @splitter.consumed_bytes,
          line_number: first_pending ? first_pending.start_line : @splitter.pending_start_line,
          record_count: @next_sequence,
          physical_record_count: @next_record_number,
          complete: first_pending.nil? && @finished,
          pending_start_byte: first_pending&.start_byte,
          pending_end_byte: first_pending&.end_byte,
          pending_start_line: first_pending&.start_line,
          pending_end_line: first_pending&.end_line
        }
      end

      def resume_from(checkpoint)
        raise CheckpointError, 'checkpoint must be a Hash' unless checkpoint.is_a?(Hash)

        normalized = checkpoint.each_with_object({}) { |(key, value), hash| hash[key.to_sym] = value }
        raise CheckpointError, 'checkpoint format does not match' if normalized[:format] && normalized[:format] != :legacy_csv

        saved_identity = normalized[:input_identity]
        if saved_identity && @input_identity && saved_identity != @input_identity
          raise InputIdentityMismatch,
                "checkpoint belongs to #{saved_identity.inspect}, but input is #{@input_identity.inspect}"
        end

        offset = normalized[:byte_offset]
        raise CheckpointError, 'checkpoint has no byte_offset' unless offset.is_a?(Integer) && offset >= 0

        @skip_to = offset
        @skip_line = normalized[:pending_start_line] || normalized[:line_number]
        @next_sequence = normalized[:record_count].to_i
        @next_record_number = normalized[:physical_record_count].to_i
        @finished = normalized[:complete] == true
        @splitter.rebase(offset, @skip_line || 1) if @finished
        self
      end

      alias resume resume_from

      def pending_range
        span = @pending_spans.first || @splitter.pending
        return nil if span.nil?

        SourceRange.new(span, input_identity: @input_identity).to_h
      end

      def pending_start_byte
        pending_range && pending_range[:start_byte]
      end

      def pending_end_byte
        pending_range && pending_range[:end_byte]
      end

      def pending_start_line
        pending_range && pending_range[:start_line]
      end

      def pending_end_line
        pending_range && pending_range[:end_line]
      end

      def each_from_checkpoint(checkpoint)
        return enum_for(:each_from_checkpoint, checkpoint) unless block_given?

        resume_from(checkpoint)
        each { |record| yield record }
      end

      private

      def validate_options!
        options = @options
        raise SmarterCSV::ValidationError, 'legacy row_sep must be a non-empty String' unless options[:row_sep].is_a?(String) && !options[:row_sep].empty?
        raise SmarterCSV::ValidationError, 'legacy col_sep must be a non-empty String' unless options[:col_sep].is_a?(String) && !options[:col_sep].empty?
        raise SmarterCSV::ValidationError, 'legacy quote_char must be a single byte' unless options[:quote_char].is_a?(String) && options[:quote_char].bytesize == 1
        raise SmarterCSV::ValidationError, 'legacy chunk_size must be an Integer >= 1' unless options[:chunk_size].is_a?(Integer) && options[:chunk_size] >= 1
        raise SmarterCSV::ValidationError, 'legacy columns must be an Integer >= 1' unless options[:columns].nil? || (options[:columns].is_a?(Integer) && options[:columns] >= 1)
        raise SmarterCSV::ValidationError, 'legacy headers must be an Array' unless options[:headers].nil? || options[:headers].is_a?(Array)
        unless %i[legacy standard].include?(options[:quote_boundary])
          raise SmarterCSV::ValidationError, 'legacy quote_boundary must be :legacy or :standard'
        end
      end

      def resolve_expected_columns
        return @headers.size if @headers && !@headers.empty?

        @options[:columns]
      end

      def resolve_input_identity
        return @options[:input_identity] if @options[:input_identity]

        if @input.is_a?(String) || @input.respond_to?(:to_path)
          path = @input.respond_to?(:to_path) ? @input.to_path : @input
          return File.expand_path(path)
        end

        "#{@input.class}:#{@input.object_id}"
      end

      def rewind_source(io)
        return unless io.respond_to?(:rewind)

        io.rewind
      rescue SystemCallError, IOError, NotImplementedError
        nil
      end

      def stream_input?
        return true if @input.is_a?(String)

        @input.respond_to?(:rewind) || @input.respond_to?(:to_path)
      end

      def reset_read_state!
        @splitter.rebase(0, 1)
        @next_sequence = 0
        @next_record_number = 0
        @finished = false
        @pending_spans = []
        @rejections.clear if @rejections.respond_to?(:clear)
      end

      def run_source(&block)
        io = open_source
        reopen_source(io) if @finished && stream_input? && @pending_spans.empty? && @skip_to.nil?
        skip_source(io)

        emit_pending(&block)

        while (chunk = io.read(@options[:chunk_size]))
          break if chunk.empty?

          @pending_spans.concat(@splitter.feed(chunk))
          emit_pending(&block)
        end

        finish_pending(&block)
      ensure
        io.close if @owns_io && io.respond_to?(:close)
      end

      def reopen_source(io)
        reset_read_state!
        rewind_source(io)
        @splitter.rebase(0, 1)
      end

      def emit_pending(final: false, &block)
        until @pending_spans.empty?
          span = @pending_spans.first
          event = emit_span(span, final: final)
          if event.is_a?(Record)
            @pending_spans.shift
            @next_sequence += 1
            @next_record_number += 1
            yield event
          else
            @pending_spans.shift
            reject(event)
          end
        end
      end

      def finish_pending(&block)
        return if @finished

        @finished = true
        span = @splitter.pending
        if span
          @pending_spans << span
          @splitter.consume_pending!
        end
        emit_pending(final: true, &block)
      end

      def open_source
        if @input.respond_to?(:read)
          @owns_io = false
          @input
        else
          path = @input.respond_to?(:to_path) ? @input.to_path : @input
          @owns_io = true
          File.open(path, 'rb')
        end
      end

      def skip_source(io)
        target = @skip_to
        @skip_to = nil
        target = @source_position if target.nil? && @source_position
        return if target.nil? || target.zero?

        skipped = 0
        if io.respond_to?(:seek)
          io.seek(target)
          skipped = target
        else
          remaining = target
          while remaining.positive?
            chunk = io.read([remaining, @options[:chunk_size]].min)
            break if chunk.nil? || chunk.empty?

            remaining -= chunk.bytesize
            skipped += chunk.bytesize
          end
        end

        @splitter.rebase(skipped, @skip_line || 1)
      end

      def emit_span(span, final: false)
        result = if final && (span.raw.bytesize.positive? && ((!@options[:emit_final_record]) || @splitter.pending_in_quotes?))
                   unfinished_rejection(span)
                 else
                   parse_span(span)
                 end
        if result.is_a?(Rejection)
          result
        else
          Record.new(
            fields: result.fetch(:fields),
            raw: result.fetch(:raw),
            source_range: SourceRange.new(span, input_identity: @input_identity),
            sequence: @next_sequence,
            headers: @headers,
            input_identity: @input_identity
          )
        end
      end

      def parse_span(span)
        raw = span.raw.dup.force_encoding(@encoding)
        unless raw.valid_encoding?
          return make_rejection(:invalid_encoding, InvalidEncoding.new('record is not valid in the configured encoding'),
                                raw, span)
        end

        body = raw
        row_sep = @options[:row_sep]
        if body.end_with?(row_sep)
          body = body.byteslice(0, body.bytesize - row_sep.bytesize)
          body = body.force_encoding(@encoding)
        end

        elements, data_size = @outer_parser.parse(body, @parsed_options)
        return make_rejection(:unclosed_quote, UnclosedQuote.new('Unclosed quoted field detected in legacy record'), raw, span) if data_size == -1

        fields = elements.map { |value| value.nil? ? '' : value }
        decoded = []
        fields.each_with_index do |value, index|
          begin
            decoded << Escape.decode(value, encoding: @encoding)
          rescue InvalidEscape => e
            return make_rejection(
              :invalid_escape, e, raw, span,
              fields: fields, field_index: index, escape_offset: e.byte_offset
            )
          end
        end

        expected = expected_columns
        if expected.nil? && !@options[:headers]
          @expected_columns = decoded.size
          expected = @expected_columns
        end
        if expected && decoded.size < expected
          return make_rejection(
            :insufficient_columns,
            ColumnCountMismatch.new("expected at least #{expected} columns, got #{decoded.size}"),
            raw, span, fields: decoded
          )
        end
        if !@options[:allow_extra_columns] && expected && decoded.size > expected
          return make_rejection(
            :excess_columns,
            ColumnCountMismatch.new("expected exactly #{expected} columns, got #{decoded.size}"),
            raw, span, fields: decoded
          )
        end

        { fields: decoded, raw: raw }
      rescue SmarterCSV::MalformedCSV => e
        make_rejection(:unclosed_quote, e, raw_for(span), span)
      rescue SmarterCSV::Error, ArgumentError => e
        make_rejection(:malformed, e, raw_for(span), span)
      end

      def raw_for(span)
        span.raw.dup.force_encoding(@encoding)
      end

      def unfinished_rejection(span)
        raw = raw_for(span)
        error = UnclosedQuote.new('Unclosed quoted field detected at end of legacy stream')
        make_rejection(:unclosed_quote, error, raw, span)
      end

      def expected_columns
        @expected_columns ||= @options[:columns]
      end

      def make_rejection(reason, error, raw, span, fields: nil, field_index: nil, escape_offset: nil)
        Rejection.new(
          reason: reason,
          error: error,
          raw: raw,
          source_range: SourceRange.new(span, input_identity: @input_identity),
          sequence: @next_record_number,
          fields: fields,
          input_identity: @input_identity,
          field_index: field_index,
          escape_offset: escape_offset
        )
      end

      def reject(rejection)
        @next_record_number += 1
        case @on_reject
        when nil, false, :skip
          @rejections << rejection if @options[:collect_rejections]
        when :collect
          @rejections << rejection
        when :raise
          raise rejection.error
        else
          @on_reject.call(rejection)
          @rejections << rejection if @options[:collect_rejections]
        end
      end
    end

    class Writer
      DEFAULT_OPTIONS = {
        col_sep: ',',
        encoding: nil,
        force_quotes: false,
        headers: nil,
        quote_char: '"',
        row_sep: "\n",
        write_bom: false,
      }.freeze

      attr_reader :options

      def self.render_fields(fields, options = {})
        opts = DEFAULT_OPTIONS.merge(options)
        quote_char = opts[:quote_char]
        escaped_quote = quote_char * 2
        col_sep = opts[:col_sep]
        row_sep = opts[:row_sep]
        force = opts[:force_quotes]

        encoded = fields.map { |value| Escape.encode(value.to_s) }
        rendered = encoded.map do |value|
          needs_quote = force || value.include?(col_sep) || value.include?(row_sep) ||
                        value.include?(quote_char) || value.include?("\r") || value.include?("\n")
          if needs_quote
            "#{quote_char}#{value.gsub(quote_char, escaped_quote)}#{quote_char}"
          else
            value
          end
        end
        rendered.join(col_sep) + row_sep
      end

      def initialize(destination = nil, given_options = {})
        @options = DEFAULT_OPTIONS.merge(given_options)
        @headers = @options[:headers]&.dup
        if destination.nil?
          @io = StringIO.new
          @owns_io = true
          @render_to_string = true
        elsif destination.respond_to?(:write)
          @io = destination
          @owns_io = false
          @render_to_string = false
        else
          path = destination.respond_to?(:to_path) ? destination.to_path : destination
          mode = @options[:encoding] ? "w+:#{@options[:encoding]}" : 'w+'
          @io = File.open(path, mode)
          @owns_io = true
          @render_to_string = false
        end

        @io.write("\xEF\xBB\xBF") if @options[:write_bom]
      end

      def <<(data)
        case data
        when Record
          write_fields(data.fields)
        when Hash
          write_fields(hash_fields(data))
        when Array
          if data.all? { |item| item.is_a?(Record) || item.is_a?(Hash) || item.is_a?(Array) }
            data.each { |item| self << item }
          else
            write_fields(data)
          end
        else
          raise SmarterCSV::InvalidInputData, "Invalid legacy record data: #{data.class}"
        end
        self
      end

      def write(data)
        self << data
      end

      def finalize
        @io.flush
        @io.rewind if @render_to_string
        result = @render_to_string ? @io.string : nil
        @io.close if @owns_io && !@render_to_string
        result
      end

      def string
        @io.string
      end

      private

      def write_fields(fields)
        @io.write(Writer.render_fields(fields, @options))
      end

      def hash_fields(hash)
        headers = @headers || hash.keys
        headers.map { |header| hash.key?(header) ? hash[header] : hash[header.to_s] }
      end
    end

    module_function

    def decode(value, encoding: nil)
      Escape.decode(value, encoding: encoding)
    end

    def encode(value)
      Escape.encode(value)
    end

    def each(input, options = {}, &block)
      Reader.new(input, options).each(&block)
    end

    def process(input, options = {})
      Reader.new(input, options).read_all
    end

    def parse_line(line, options = {})
      parser = OuterParser.new(Reader::DEFAULT_OPTIONS.merge(options))
      parsed_options = Reader::DEFAULT_OPTIONS.merge(options)
      body = line
      row_sep = parsed_options[:row_sep]
      body = body.byteslice(0, body.bytesize - row_sep.bytesize) if body.end_with?(row_sep)
      elements, _size = parser.parse(body, parsed_options)
      elements.map { |value| decode(value.to_s, encoding: parsed_options[:encoding]) }
    end

    def write(records, options = {})
      writer = Writer.new(nil, options)
      records.each { |record| writer << record }
      writer.finalize
    end
  end

  LegacyReader = Legacy::Reader
  LegacyWriter = Legacy::Writer
  LegacyRecord = Legacy::Record
  LegacyRejection = Legacy::Rejection
  LegacyExchange = Legacy
end
