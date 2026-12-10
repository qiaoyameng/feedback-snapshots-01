# frozen_string_literal: true

require "json"
require "stringio"
require "digest"

class CSV
  # Ingestion of concatenated legacy CSV streams whose segments carry
  # independent, unquoted version signatures followed by their formal
  # header rows.
  module Archive
    # A logical column of the unified receiving template. Positions, not
    # names, are authoritative, so duplicated header names stay distinct.
    Column = Struct.new(:template_position, :key, :name, :value,
                        :source_column, :source_header, keyword_init: true)

    # One verified business row in unified template order, together with
    # the edition and original column positions it came from.
    Record = Struct.new(:sequence, :version, :segment, :physical_line,
                        :byte_offset, :byte_size, :raw_row, :raw_text,
                        :fields, keyword_init: true) do
      def [](key)
        field = fields.find { |candidate| candidate.key == key }
        field&.value
      end

      def value_of(key)
        self[key]
      end

      def source_position_of(key)
        field = fields.find { |candidate| candidate.key == key }
        return nil unless field
        {
          column: field.source_column,
          header: field.source_header,
        }
      end

      def to_h
        fields.each_with_object({}) do |field, result|
          result[field.key] = field.value
        end
      end

      # Edition plus the unified values, independent of where the bytes
      # sit in the stream. Identifies the business row across reopens.
      def fingerprint
        canonical = ([version] + fields.map(&:value)).collect do |value|
          value.nil? ? "\0NIL" : value.to_s
        end
        Digest::SHA256.hexdigest(canonical.join("\u001F"))
      end
    end

    # A leading stream line that is neither a version signature nor a
    # business row (for example the duplicated stream title note).
    Preamble = Struct.new(:cells, :physical_line, :byte_offset,
                          keyword_init: true)

    # Metadata for one signed segment of the stream.
    Segment = Struct.new(:index, :version, :header, :map,
                         :version_byte_offset, :header_byte_offset,
                         :first_sequence, :last_sequence, keyword_init: true)

    # Raised on structural damage: missing header after a signature, an
    # unexpected row between segments, or a header that does not match the
    # declared edition.
    class FormatError < StandardError
    end

    # Raised when reopening a stream finds a different business row
    # (content fingerprint mismatch) at a receipted business number.
    class PositionMismatch < StandardError
    end

    # Report emitted, without consuming further rows, when a tail segment
    # carries an edition that is not part of the schema.
    class UnknownVersion < StandardError
      attr_reader :version, :byte_offset, :physical_line, :next_sequence,
                  :raw_line

      def initialize(version:, byte_offset:, physical_line:,
                     next_sequence:, raw_line:)
        @version = version
        @byte_offset = byte_offset
        @physical_line = physical_line
        @next_sequence = next_sequence
        @raw_line = raw_line
        super("Unknown edition #{version.inspect}: pending review from " \
              "business row ##{next_sequence} at byte #{byte_offset} " \
              "(physical line #{physical_line})")
      end
    end

    # Positional description of an edition: +map+ gives, for every template
    # position, the source column that fills it.
    class Schema
      attr_reader :template_columns, :versions, :version_prefix

      def initialize(template_columns:, versions:, version_prefix: "Version:")
        @template_columns = template_columns
        @versions = versions
        @version_prefix = version_prefix
      end

      def self.default
        new(
          template_columns: [
            {key: :lot, name: "批号"},
            {key: :count, name: "件数"},
            {key: :remark, name: "备注"},
          ],
          versions: {
            "A" => {headers: ["批号", "件数", "备注"], map: [0, 1, 2]},
            "B" => {headers: ["件数", "批号", "备注"], map: [1, 0, 2]},
          },
        )
      end

      def known?(version)
        @versions.key?(version)
      end

      def expected_headers(version)
        @versions.fetch(version).fetch(:headers)
      end

      def map_for(version)
        @versions.fetch(version).fetch(:map)
      end

      def signature?(raw_text, raw_row)
        return false unless raw_row.size == 1
        return false if raw_text.start_with?('"')
        first_line = raw_text.split(/\r\n|\r|\n/, 2).first
        prefix = @version_prefix
        return false unless first_line&.start_with?(prefix)
        first_line.length > prefix.length
      end

      def signature_version(raw_row)
        raw_row.first[/#{Regexp.escape(@version_prefix)}\K.+\z/]
      end
    end

    # Non-blocking view over a real IO (pipe, socket, file). The CSV
    # parser's row-separator auto-detection and InputsScanner#eof? would
    # otherwise block on an open stream until more data or EOF arrives.
    # This wrapper turns those calls into "return whatever is available",
    # so verified rows are emitted without waiting for EOF.
    class StreamIO
      attr_reader :bytes_read

      def initialize(io, encoding: Encoding::UTF_8)
        @io = io
        @encoding = encoding
        @buffer = +"".b
        @closed = false
        @bytes_read = 0
      end

      def gets(separator = $/, limit = nil)
        wait_for_data if @buffer.empty? && !@closed
        drain
        if separator.nil?
          take(limit || @buffer.bytesize)
        else
          separator = separator.to_s
          index = @buffer.index(separator)
          needed = if index
                     index + separator.bytesize
                   else
                     @buffer.bytesize
                   end
          needed = limit if limit && needed > limit
          take(needed)
        end
      end

      def eof?
        drain
        @buffer.empty? && @closed
      end

      def read(length = nil)
        drain
        take(length || @buffer.bytesize)
      end

      def close
        @io.close unless @io.closed?
      end

      def closed?
        @io.closed?
      end

      private

      def wait_for_data
        return if @closed
        readable, = IO.select([@io], nil, nil, nil)
        drain if readable
      rescue IOError, Errno::EBADF
        @closed = true
      end

      def drain
        until @closed
          chunk = @io.read_nonblock(8192, exception: false)
          case chunk
          when nil
            @closed = true
            break
          when :wait_readable
            break
          else
            @buffer << chunk.b
            @bytes_read += chunk.bytesize
          end
        end
      rescue IOError
        @closed = true
      end

      # Returns up to +length+ bytes tagged with the stream encoding,
      # retreating to the last character boundary so a multibyte character
      # is never split across parser chunks.
      def take(length)
        length = @buffer.bytesize if length.nil?
        return nil if length.zero? && @closed && @buffer.empty?
        return +"".b.force_encoding(@encoding) if length.zero?
        length = [length, @buffer.bytesize].min
        length = valid_boundary(length)
        chunk = @buffer.byteslice(0, length).force_encoding(@encoding)
        @buffer = @buffer.byteslice(length, @buffer.bytesize) || +"".b
        chunk
      end

      def valid_boundary(length)
        return length if length >= @buffer.bytesize
        candidate = @buffer.byteslice(0, length)
        return length if candidate.force_encoding(@encoding).valid_encoding?
        boundary = length
        boundary -= 1 while boundary > 0 &&
          !@buffer.byteslice(0, boundary).force_encoding(@encoding).valid_encoding?
        boundary
      end
    end

    # Streams raw CSV records into unified, edition-aware Record objects.
    class Receiver
      attr_reader :records, :preamble, :segments, :unknown, :coverage

      def initialize(schema: Schema.default, allow_preamble: true,
                     encoding: Encoding::UTF_8)
        @schema = schema
        @allow_preamble = allow_preamble
        @encoding = encoding
        @records = []
        @preamble = []
        @segments = []
        @unknown = nil
        @coverage = nil
      end

      def self.run(source, **options, &block)
        new(**options).run(source, &block)
      end

      # Yields every verified business row as soon as its physical record
      # has been parsed; callers never have to wait for EOF, even when a
      # remark spans many quoted lines.
      def run(source)
        io = to_io(source)
        csv = CSV.new(io)
        parser = csv.send(:parser)

        state = :expect_version
        segment = nil
        byte_cursor = 0
        physical_line = 1
        sequence = 0

        csv.each do |raw_row|
          raw_text = parser.line
          start_byte = byte_cursor
          start_line = physical_line
          byte_cursor += raw_text.bytesize
          physical_line += count_separators(raw_text, parser.row_separator)

          if @schema.signature?(raw_text, raw_row)
            version = @schema.signature_version(raw_row)
            unless @schema.known?(version)
              @unknown = UnknownVersion.new(
                version: version,
                byte_offset: start_byte,
                physical_line: start_line,
                next_sequence: sequence + 1,
                raw_line: raw_text,
              )
              finalize_coverage(byte_cursor)
              break
            end
            segment = Segment.new(
              index: @segments.size + 1,
              version: version,
              header: nil,
              map: @schema.map_for(version),
              version_byte_offset: start_byte,
              header_byte_offset: nil,
              first_sequence: nil,
              last_sequence: nil,
            )
            @segments << segment
            state = :expect_header
            next
          end

          case state
          when :expect_version
            unless @allow_preamble
              raise FormatError,
                    "unexpected row before first version signature: " \
                    "#{raw_row.inspect}"
            end
            @preamble << Preamble.new(
              cells: raw_row,
              physical_line: start_line,
              byte_offset: start_byte,
            )
          when :expect_header
            validate_header(segment, raw_row)
            segment.header = raw_row
            segment.header_byte_offset = start_byte
            state = :data
          when :data
            sequence += 1
            record = build_record(segment, sequence, raw_row, raw_text,
                                  start_byte, start_line)
            segment.first_sequence ||= sequence
            segment.last_sequence = sequence
            @records << record
            yield(record) if block_given?
          end
        end

        finalize_coverage(byte_cursor)
        self
      end

      def verified?
        @unknown.nil?
      end

      # The unified receiving table: one archival row per verified business
      # row, carrying its edition and the original column of every field.
      def receipts
        @records.collect do |record|
          {
            sequence: record.sequence,
            version: record.version,
            segment: record.segment,
            physical_line: record.physical_line,
            byte_offset: record.byte_offset,
            byte_size: record.byte_size,
            fields: record.to_h,
            source_columns: record.fields.each_with_object({}) do |field, result|
              result[field.key] = field.source_column
            end,
          }
        end
      end

      private

      def to_io(source)
        if source.is_a?(StringIO)
          source
        elsif source.respond_to?(:read_nonblock)
          StreamIO.new(source, encoding: @encoding)
        elsif source.respond_to?(:gets)
          source
        else
          StringIO.new(source)
        end
      end

      def count_separators(raw_text, row_separator)
        if row_separator.empty?
          0
        else
          raw_text.scan(Regexp.new(Regexp.escape(row_separator))).size
        end
      end

      def validate_header(segment, header)
        expected = @schema.expected_headers(segment.version)
        unless header == expected
          raise FormatError,
                "segment #{segment.index} declares edition " \
                "#{segment.version.inspect} but its header is " \
                "#{header.inspect}, expected #{expected.inspect}"
        end
      end

      def build_record(segment, sequence, raw_row, raw_text,
                       start_byte, start_line)
        fields = @schema.template_columns.each_with_index.collect do |column, position|
          source_column = segment.map[position]
          Column.new(
            template_position: position,
            key: column.fetch(:key),
            name: column.fetch(:name),
            value: raw_row[source_column],
            source_column: source_column,
            source_header: segment.header[source_column],
          )
        end
        Record.new(
          sequence: sequence,
          version: segment.version,
          segment: segment.index,
          physical_line: start_line,
          byte_offset: start_byte,
          byte_size: raw_text.bytesize,
          raw_row: raw_row,
          raw_text: raw_text,
          fields: fields,
        )
      end

      def finalize_coverage(byte_cursor)
        @coverage = {
          first_sequence: @records.first&.sequence,
          last_sequence: @records.last&.sequence,
          row_count: @records.size,
          byte_range: [0, byte_cursor],
          segments: @segments.collect do |segment|
            {
              index: segment.index,
              version: segment.version,
              first_sequence: segment.first_sequence,
              last_sequence: segment.last_sequence,
              version_byte_offset: segment.version_byte_offset,
              header_byte_offset: segment.header_byte_offset,
            }
          end,
        }
      end
    end

    # Persistent bookkeeping of what has been sent downstream and which
    # answers have come back. Reopening the same ledger is the basis of
    # crash recovery.
    class Ledger
      RECEIVED = "received"
      ACKNOWLEDGED = "acknowledged"

      attr_reader :path, :drifted

      def initialize(path = nil)
        @path = path
        @entries = load_entries
        @drifted = []
      end

      def mark_sent(record, token)
        @entries[record.sequence] = {
          "sequence" => record.sequence,
          "fingerprint" => record.fingerprint,
          "version" => record.version,
          "segment" => record.segment,
          "original_position" => position_hash(record),
          "latest_position" => position_hash(record),
          "status" => RECEIVED,
          "token" => token,
        }
        save!
      end

      # Re-registers a reopened row against the same business number.
      # Content identity (fingerprint) is hard-checked; a pure layout shift
      # only refreshes the latest position, keeping the original position
      # intact for archival lookups.
      def check_in(record)
        entry = @entries[record.sequence]
        return :new unless entry
        if entry["fingerprint"] != record.fingerprint
          raise PositionMismatch,
                "business row ##{record.sequence} content does not match " \
                "the receipted row"
        end
        current = position_hash(record)
        if entry["latest_position"] != current
          entry["latest_position"] = current
          @drifted << record.sequence unless @drifted.include?(record.sequence)
          save!
        end
        entry["status"] == ACKNOWLEDGED ? :acknowledged : :received
      end

      def complete_ack(record, token = nil)
        entry = @entries.fetch(record.sequence) do
          raise FormatError,
                "cannot complete an answer for unknown business row " \
                "##{record.sequence}"
        end
        entry["token"] = token || entry["token"]
        entry["status"] = ACKNOWLEDGED
        save!
        entry["token"]
      end

      def received?(sequence)
        @entries.key?(sequence)
      end

      def acknowledged?(sequence)
        status_of(sequence) == ACKNOWLEDGED
      end

      def status_of(sequence)
        @entries[sequence]&.fetch("status")
      end

      def token_of(sequence)
        @entries[sequence]&.fetch("token")
      end

      # Immutable position captured at first publication, used to flip back
      # through the original template.
      def original_position_of(sequence)
        @entries[sequence]&.fetch("original_position")
      end

      def latest_position_of(sequence)
        @entries[sequence]&.fetch("latest_position")
      end

      # Cross-checks downstream receipts against the ledger. Returns the
      # in-flight rows (held downstream, answer missing) together with
      # their tokens and the original positions needed to complete only
      # their answers.
      def reconcile(downstream_sequences)
        downstream = downstream_sequences.uniq
        missing_acks = downstream.select do |sequence|
          received?(sequence) && !acknowledged?(sequence)
        end
        unknown_downstream = downstream.reject { |sequence| received?(sequence) }
        absent_downstream = @entries.keys.reject do |sequence|
          downstream.include?(sequence)
        end
        {
          missing_acks: missing_acks.collect do |sequence|
            {
              sequence: sequence,
              token: token_of(sequence),
              position: original_position_of(sequence),
            }
          end,
          unknown_to_ledger: unknown_downstream,
          absent_downstream: absent_downstream,
        }
      end

      def receipts(segment: nil)
        @entries.each_value.select do |entry|
          segment.nil? || entry["segment"] == segment
        end
      end

      def to_h
        deep_dup(@entries)
      end

      private

      def position_hash(record)
        {
          "byte_offset" => record.byte_offset,
          "byte_size" => record.byte_size,
          "physical_line" => record.physical_line,
        }
      end

      def load_entries
        return {} unless @path && File.exist?(@path) && !File.zero?(@path)
        JSON.parse(File.read(@path)).each_with_object({}) do |(key, entry), result|
          result[key.to_i] = entry
        end
      end

      def save!
        return unless @path
        File.write(@path, JSON.generate(@entries))
      end

      def deep_dup(value)
        JSON.parse(JSON.generate(value))
      end
    end

    # Coordinates delivery against a Ledger and a downstream endpoint.
    # A business row is published at most once; after a crash the row held
    # downstream only gets its missing answer on recovery, while rows not
    # yet persisted are published normally.
    #
    # The downstream object must respond to:
    # - +publish(record)+ -> opaque delivery token;
    # - +complete_answer(token)+ -> completes the answer for a row already
    #   held downstream;
    # - optionally +held_sequences+ -> business numbers currently held
    #   downstream (their confirmation was lost).
    class Dispatcher
      attr_reader :ledger, :delivered, :recovered, :skipped, :receiver

      def initialize(ledger:, downstream:, schema: Schema.default,
                     held_sequences: nil)
        @ledger = ledger
        @downstream = downstream
        @schema = schema
        @held_sequences = held_sequences
        @delivered = []
        @recovered = []
        @skipped = []
      end

      def run(source)
        held = held_sequences
        @receiver = Receiver.new(schema: @schema)
        @receiver.run(source) do |record|
          sequence = record.sequence
          state = @ledger.check_in(record)
          case state
          when :acknowledged
            @skipped << sequence
          when :received
            recover_answer(record, held)
          else
            publish_new(record)
          end
        end
        @receiver
      end

      private

      def held_sequences
        @held_sequences ||=
          if @downstream.respond_to?(:held_sequences)
            @downstream.held_sequences
          else
            []
          end
      end

      def recover_answer(record, held)
        unless held.include?(record.sequence)
          raise FormatError,
                "business row ##{record.sequence} is marked received but " \
                "downstream does not hold it"
        end
        token = @ledger.token_of(record.sequence)
        @downstream.complete_answer(token)
        @ledger.complete_ack(record, token)
        @recovered << record.sequence
      end

      def publish_new(record)
        token = @downstream.publish(record)
        @ledger.mark_sent(record, token)
        @ledger.complete_ack(record, token)
        @delivered << record.sequence
      end
    end
  end
end
