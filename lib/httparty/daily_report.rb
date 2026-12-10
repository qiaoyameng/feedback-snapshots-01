# frozen_string_literal: true

require 'csv'

module HTTParty
  # Reads a financial daily report delivered either as one downloadable CSV
  # response or as a sequence of body fragments (for example a streaming
  # download), and reports what may be published versus what is still pending.
  #
  # == Report shape
  #
  # The required columns are +store+, +qty+ and +note+. +qty+ must be a non
  # negative integer. A header made of exactly those columns is complete. A
  # header such as +store,qty+ is incomplete; the header that actually arrived
  # is still reported so the caller can see the shortfall.
  #
  # == Preview and ledger
  #
  # Rows whose record boundary has been seen are exposed through #preview_rows
  # as soon as they arrive, but they only become the formal account (#rows)
  # once #finish confirms the whole body and its trailing record. Before
  # +finish+ the state is +:waiting+; after a clean +finish+ it is
  # +:published+. A body whose last record never closes cleanly is
  # +:quarantined+ as a whole, while rows previewed before that point remain
  # individually retrievable through #preview_rows.
  #
  # == Retries and redirects
  #
  # #abort! interrupts the current delivery but keeps confirmed preview rows.
  # A later delivery replays at the record level: a matching row keeps its
  # original provenance and is not added a second time, while a differing
  # record quarantines the item rather than publishing a doubled account.
  # Fragments from a redirect's own body are ignored entirely, because the
  # redirect body is not the report.
  #
  # == Streaming memory
  #
  # Only the bytes of the one record that has not closed yet are retained
  # between calls. Complete short rows are drained immediately, so raising the
  # number of short rows does not raise #staged_bytes.
  class DailyReport
    REQUIRED_COLUMNS = %w[store qty note].freeze
    INCOMPLETE_COLUMNS = %w[store qty].freeze
    NON_NEGATIVE_INTEGER = /\A[0-9]+\z/.freeze
    HTML_TYPES = %w[text/html application/xhtml+xml].freeze

    # One verified report row. +origin+ is the address that actually served
    # the bytes and +offset+ is the byte offset of the record within that
    # delivery, so a previewed row can be re-opened at its true source.
    Row = Struct.new(:store, :qty, :note, :origin, :offset, :sequence, keyword_init: true) do
      def to_h
        {store: store, qty: qty, note: note}
      end

      def key
        [store, qty, note]
      end
    end

    # A delivery that carried no report body, such as an HTML notification or
    # a non-success status. These are only listed as waiting to be fetched.
    Pending = Struct.new(:origin, :media_type, :reason, keyword_init: true)

    # Snapshot returned by #feed, #finish, #hold and #retry_with.
    Outcome = Struct.new(:state, :preview, :header, :reason, keyword_init: true) do
      def waiting?
        state == :waiting
      end

      def published?
        state == :published
      end

      def pending?
        state == :pending
      end

      def quarantined?
        state == :quarantined
      end

      def to_h
        {state: state, preview: preview, header: header, reason: reason}
      end
    end

    # One delivery observed for this report.
    Entry = Struct.new(:origin, :media_type, :code, :bytes, :state, keyword_init: true)

    attr_reader :state, :header, :media_type, :uri, :staged_bytes, :reason,
      :pending

    def initialize(origin: nil, media_type: nil)
      @uri = origin
      @media_type = media_type
      @state = :pending
      @header = nil
      @layout = nil
      @buffer = ''.b
      @buffer_offset = 0
      @staged_bytes = 0
      @preview = []
      @ledger = []
      @pending = []
      @entries = []
      @attempt = nil
      @attempt_record_index = 0
      @replay = []
      @attempts = 0
      @structural_error = nil
      @finished = false
    end

    # Reads one already-fetched response as a whole report.
    def self.from_response(response)
      report = new
      report.absorb_response(response)
      report.finish
      report
    end

    # Fetches one report through the ordinary download entry point.
    def self.get(path, options = {}, client: HTTParty)
      from_response(client.get(path, options.merge(stream_body: false)))
    end

    # Fetches one report through the fragment-by-fragment entry point. The
    # returned report has already seen its final #finish.
    def self.stream(path, options = {}, client: HTTParty, &block)
      report = new
      client.get(path, options.merge(stream_body: true)) do |fragment|
        report << fragment
        block.call(report, fragment) if block
      end
      report.finish
      report
    end

    # Adds a streamed fragment. Response fragments from redirect hops are
    # ignored, so a redirect body that happens to look like CSV is never
    # counted.
    def <<(fragment)
      if fragment.respond_to?(:http_response)
        absorb_fragment(fragment)
      else
        feed(fragment.to_s)
      end
      self
    end
    alias_method :push, :<<

    # Adds bytes for the current delivery. +offset+ is the byte offset of the
    # first byte within that delivery.
    def feed(text, origin: nil, media_type: nil, offset: nil)
      return outcome_for(@state) if @finished

      start_attempt(origin, media_type, offset) if @attempt.nil?

      @uri ||= origin
      @media_type ||= media_type

      if text && !text.to_s.empty?
        @buffer << text.to_s.b
        @attempt.bytes += text.to_s.bytesize
      end

      drain
      @state = :quarantined if @structural_error
      @reason = @structural_error
      outcome_for(@state)
    end

    # Signals that no more bytes will arrive and runs the trailing checks.
    def finish
      return outcome_for(@state) if @finished

      @finishing = true

      if @state == :pending && @attempt.nil?
        # A notification was already held; finishing adds nothing new.
        @finished = true
        return outcome_for(:pending)
      end

      drain
      @reason = @structural_error
      @state = @structural_error ? :quarantined : final_state
      @finished = true
      add_entry(@state)
      outcome_for(@state)
    end

    # Records a delivery that carried no usable report, such as an HTML 200
    # notification. Such an entry is only pending retrieval.
    def hold(reason = 'no report body', origin: nil, media_type: nil, code: nil)
      @uri ||= origin
      @media_type ||= media_type
      @state = :pending
      @reason = reason
      entry = Pending.new(origin: origin || @uri, media_type: media_type || @media_type, reason: reason)
      if @pending.any? && @pending.last.reason == reason
        @pending[-1] = entry
      else
        @pending << entry
      end
      @entries << Entry.new(origin: entry.origin, media_type: entry.media_type, code: code, bytes: 0, state: :pending)
      outcome_for(:pending)
    end

    # Interrupts the current delivery. Bytes of the record that never closed
    # are discarded; confirmed preview rows stay addressable.
    def abort!
      @buffer = ''.b
      @buffer_offset = 0
      @staged_bytes = 0
      @header = nil
      @layout = nil
      @structural_error = nil
      @reason = nil
      @attempt = nil
      @attempt_record_index = 0
      @attempts += 1
      @state = @preview.empty? ? :pending : :waiting
      self
    end

    # Drops the last held/pending result and starts a fresh delivery, so a
    # later delivery replaces that pending result instead of being listed
    # beside it.
    def retry!
      @finished = false
      @pending.pop
      @buffer = ''.b
      @buffer_offset = 0
      @staged_bytes = 0
      @header = nil
      @layout = nil
      @structural_error = nil
      @reason = nil
      @attempt = nil
      @attempt_record_index = 0
      @replay = @attempts.positive? ? @preview.dup : []
      @state = :waiting
      self
    end

    # Replaces the last pending result with the outcome of +response+.
    def retry_with(response)
      retry!
      absorb_response(response)
      finish
    end

    # Absorbs a complete download response. HTML notifications and non-success
    # statuses are held as pending; a CSV body is fed and finished.
    def absorb_response(response)
      code = response.respond_to?(:code) ? response.code.to_i : 200
      uri = response.respond_to?(:uri) ? response.uri : nil
      media = response.respond_to?(:media_type) ? response.media_type : nil
      @uri ||= uri
      @media_type ||= media

      unless (200..299).cover?(code)
        return hold("HTTP #{code}", origin: uri, media_type: media, code: code)
      end

      if html_media_type?(media)
        return hold('HTML notification', origin: uri, media_type: media, code: code)
      end

      body = response.respond_to?(:body) ? response.body : nil
      if body.nil? || body.empty?
        return hold('empty body', origin: uri, media_type: media, code: code)
      end

      feed(body, origin: uri, media_type: media, offset: 0)
      self
    end

    # Rows verified so far. Available while waiting and after quarantine,
    # which is what makes earlier receipts individually retrievable.
    def preview_rows
      @preview
    end
    alias_method :previews, :preview_rows

    # Rows of the formal account. Empty unless the state is +:published+.
    def rows
      @ledger
    end
    alias_method :ledger, :rows

    # Number of rows in the formal account.
    def count
      @ledger.size
    end

    def entries
      @entries
    end

    def outcome
      outcome_for(@state)
    end

    private

    def final_state
      if @header.nil?
        @reason = 'empty body'
        @pending << Pending.new(origin: @uri, media_type: @media_type, reason: @reason)
        :pending
      elsif !@layout[:complete]
        @reason ||= incomplete_header_reason
        :quarantined
      elsif !@buffer.empty?
        @reason ||= 'unterminated record at end of body'
        :quarantined
      elsif @attempt_record_index < @preview.size
        # A later delivery that ends cleanly but omits rows already previewed
        # cannot confirm them; publishing would credit rows this body never
        # carried.
        @reason ||= 'delivery did not repeat every previewed row'
        :quarantined
      else
        @ledger = @preview.dup
        :published
      end
    end

    def start_attempt(origin, media_type, offset)
      @replay = @attempts.positive? ? @preview.dup : []
      @attempts += 1
      @attempt_record_index = 0
      @attempt = Entry.new(
        origin: origin || @uri,
        media_type: media_type || @media_type,
        code: 200,
        bytes: 0,
        state: :receiving
      )
      @buffer = ''.b
      @buffer_offset = offset || 0
      @header = nil
      @layout = nil
      @structural_error = nil
      @state = :waiting
    end

    def absorb_fragment(fragment)
      code = fragment.respond_to?(:code) ? fragment.code.to_i : 200

      # A redirect body is not the report. Ignoring it also keeps its rows
      # out of the account if it repeats what was already received.
      return if (300..399).cover?(code)

      media = fragment.respond_to?(:media_type) ? fragment.media_type : nil
      uri = fragment.respond_to?(:uri) ? fragment.uri : nil

      unless (200..299).cover?(code)
        return hold("HTTP #{code}", origin: uri, media_type: media, code: code)
      end

      if html_media_type?(media)
        return hold('HTML notification', origin: uri, media_type: media, code: code)
      end

      @uri ||= uri
      @media_type ||= media
      feed(fragment.to_s, origin: uri, media_type: media)
    end

    def html_media_type?(media)
      media && HTML_TYPES.include?(media.to_s.downcase)
    end

    # Parses complete records out of the buffer and leaves only the bytes of
    # a record whose closing boundary has not arrived yet.
    def drain
      cursor = 0
      loop do
        break if @structural_error
        break if cursor >= @buffer.bytesize

        if @header.nil?
          header = take_header(cursor)
          break if header.nil?
          cursor = header[:next]
          accept_header(header[:line])
          next
        end

        # A header that does not carry every required column can never
        # produce a valid row; keep it for the final report and stop before
        # pretending its rows were malformed.
        break unless @layout[:complete]

        record = take_record(cursor)
        break if record.nil?
        cursor = record[:next]
        emit(record[:fields], @buffer_offset + record[:start])
      end

      compact(cursor)
    end

    def compact(cursor)
      if cursor.positive?
        remaining = @buffer.byteslice(cursor..-1)
        @buffer = remaining || ''.b
        @buffer_offset += cursor
      end
      @staged_bytes = @buffer.bytesize
    end

    # Returns {line:, next:} for a header line, or nil when more bytes are
    # needed. Leading blank lines are skipped.
    def take_header(cursor)
      start = cursor
      loop do
        line = scan_line(start)
        return nil if line.nil?

        if blank_lines?(line[:line])
          start = line[:next]
          next
        end

        return {line: line[:line], next: line[:next]}
      end
    end

    # Returns {fields:, start:, next:} for a record, or nil when the current
    # record has not closed yet.
    def take_record(cursor)
      start = cursor
      loop do
        line = scan_line(start)
        if line.nil?
          return nil unless @finishing
          return nil if start >= @buffer.bytesize

          return final_record(start)
        end

        if blank_lines?(line[:line])
          start = line[:next]
          next
        end

        fields = parse_fields(line[:line])
        if fields.nil?
          @structural_error ||= 'record is not valid CSV'
          return nil
        end

        return {fields: fields, start: start, next: line[:next]}
      end
    end

    def final_record(start)
      tail = @buffer.byteslice(start..-1)
      unless closed_quotes?(tail)
        @structural_error ||= 'unterminated quoted field at end of body'
        return nil
      end

      fields = parse_fields(tail)
      if fields.nil?
        @structural_error ||= 'record is not valid CSV'
        return nil
      end

      {fields: fields, start: start, next: @buffer.bytesize}
    end

    # Finds the next record boundary outside quotes.
    #
    # Returns {line:, next:} where +line+ excludes the terminator and +next+
    # is the offset just past it, or nil when the buffer ends first. A CR at
    # the very end of the buffer waits for the next byte, because it may be
    # the first half of a CRLF pair.
    def scan_line(from)
      length = @buffer.bytesize
      pos = from
      in_quotes = false

      while pos < length
        byte = @buffer.getbyte(pos)

        if byte == 34
          if in_quotes && @buffer.getbyte(pos + 1) == 34
            pos += 1
          else
            in_quotes = !in_quotes
          end
        elsif !in_quotes && (byte == 13 || byte == 10)
          if byte == 13
            following = @buffer.getbyte(pos + 1)
            return nil if following.nil?

            if following == 10
              return {line: @buffer.byteslice(from, pos - from), next: pos + 2}
            end
          end
          return {line: @buffer.byteslice(from, pos - from), next: pos + 1}
        end

        pos += 1
      end
      nil
    end

    def blank_lines?(line)
      return true if line.nil?

      line.each_byte.all? { |byte| byte == 32 || byte == 9 }
    end

    def closed_quotes?(text)
      in_quotes = false
      i = 0
      length = text.bytesize
      while i < length
        if text.getbyte(i) == 34
          if in_quotes && text.getbyte(i + 1) == 34
            i += 1
          else
            in_quotes = !in_quotes
          end
        end
        i += 1
      end
      !in_quotes
    end

    def parse_fields(line)
      CSV.parse_line(line, row_sep: nil)
    rescue CSV::MalformedCSVError
      nil
    end

    def accept_header(line)
      fields = parse_fields(line)
      if fields.nil?
        @structural_error = 'header is not valid CSV'
        return
      end

      @header = fields
      names = fields.map(&:to_s)

      @layout =
        if names.sort == REQUIRED_COLUMNS.sort
          {complete: true, names: names}
        else
          {complete: false, names: names}
        end
    end

    def incomplete_header_reason
      "incomplete header: #{@header.join(',')}"
    end

    def emit(fields, offset)
      row = build_row(fields, offset)
      return if row.nil?

      replayed = @replay[@attempt_record_index]
      if replayed
        if replayed.key == row.key
          replayed.origin ||= row.origin
          replayed.offset ||= row.offset
        else
          @structural_error ||= "retry row #{@attempt_record_index + 1} conflicts with a previewed row"
          return
        end
      else
        @preview << row
      end

      @attempt_record_index += 1
    end

    def build_row(fields, offset)
      names = @layout[:names]
      if fields.length != names.length
        @structural_error ||= "row has #{fields.length} fields, header has #{names.length}"
        return nil
      end

      values = {}
      names.each_with_index { |name, index| values[name] = fields[index] }

      qty = values['qty'].to_s
      unless NON_NEGATIVE_INTEGER.match?(qty)
        @structural_error ||= "quantity is not a non-negative integer: #{qty.inspect}"
        return nil
      end

      if values['store'].nil? || values['note'].nil?
        @structural_error ||= 'row is missing a required column'
        return nil
      end

      Row.new(
        store: values['store'],
        qty: qty.to_i,
        note: values['note'],
        origin: @uri,
        offset: offset,
        sequence: @attempt_record_index + 1
      )
    end

    def add_entry(state)
      return if @attempt.nil?

      @entries << Entry.new(
        origin: @attempt.origin,
        media_type: @attempt.media_type,
        code: @attempt.code,
        bytes: @attempt.bytes,
        state: state
      )
    end

    def outcome_for(state)
      Outcome.new(state: state, preview: @preview.dup, header: @header, reason: @reason)
    end
  end
end
