# frozen_string_literal: true

require "net/ftp"
require "test/unit"
require "csv"
require "socket"
require "stringio"

# Round-trip regression for Net::FTP waybill (运单) manifests into Ruby CSV.
#
# Every scenario below drives the real Net::FTP client against a local FTP
# double (TCPServer on 127.0.0.1 with active-mode PORT data connections):
#
# 1. The new supplier serves the CRLF original in binary mode and fragments the
#    stream so one UTF-8 character and one CRLF pair are each split across two
#    blocks.  Real retrbinary must reassemble the original bytes, preserving
#    UTF-8 bytes and the CR/LF bytes inside quoted CSV fields; the final 226
#    control reply confirms complete reception and the per-record byte spans
#    are checked against the re-read bytes.
# 2. The old supplier is text-only.  The CRLF original and its LF counterpart
#    produce identical retrlines callbacks (line plus line-termination flag).
#    The archived, normalized CSV is identical for both, but the receipt must
#    distinguish that normalized equality from byte-identical originals.  The
#    final record has no line ending and its unterminated callback is verified.
# 3. The whole CRLF CSV is delivered verbatim with the final control reply
#    changed to 426: all records still parse, but the client raises
#    Net::FTPTempError and no complete-receipt (回单) can be issued.

module WaybillCsvFixture
  WAYBILL_NAME = "waybill.csv"
  SPLIT_CHAR = "◆" # ◆ U+25C6, encoded E2 97 86 in UTF-8

  HEADER = ["运单号", "承运商", "寄件人", "收件人", "备注"].freeze
  ROW_PLAIN = ["WB-20261208-0001", "顺丰速运", "杭州仓", "上海虹桥", "正常件"].freeze
  # The note deliberately contains: a lone CR (not followed by LF), a real CRLF
  # inside the quoted field, and an empty continuation line (the blank physical
  # line between the two consecutive CRLFs).
  TRICKY_NOTE = "备注甲\r备注乙\r\n\r\n空续行后#{SPLIT_CHAR}完".freeze
  ROW_TRICKY = ["WB-20261208-0002", "旧供方", "文本通道", "归档处", TRICKY_NOTE].freeze
  ROW_TAIL = ["WB-20261208-0003", "新供方", "二进制", "验收处", "末行无行尾"].freeze
  ROWS = [HEADER, ROW_PLAIN, ROW_TRICKY, ROW_TAIL].freeze

  # What the text channel can reconstruct after CRLF normalization.
  TEXT_TRICKY_NOTE = TRICKY_NOTE.gsub("\r\n", "\n").freeze
  TEXT_ROWS = ROWS.map do |row|
    if row == ROW_TRICKY
      [ROW_TRICKY[0], ROW_TRICKY[1], ROW_TRICKY[2], ROW_TRICKY[3], TEXT_TRICKY_NOTE]
    else
      row
    end
  end.freeze

  Artifact = Struct.new(:bytes, :spans, keyword_init: true)
  RecordSpan = Struct.new(:index, :row, :start_byte, :end_byte, :bytes, keyword_init: true)

  module_function

  # Builds the first (CRLF) CSV original.  Every record except the last is
  # terminated by CRLF; the final record has no line ending.  Each placed
  # record segment keeps its exact byte span.
  def build_crlf_artifact
    segments = ROWS.each_with_index.map do |row, index|
      encoded = CSV.generate_line(row, row_sep: "\r\n")
      encoded = encoded.sub(/\r\n\z/, "") if index == ROWS.size - 1
      encoded.b
    end
    bytes = segments.join
    spans = []
    offset = 0
    segments.each_with_index do |segment, index|
      spans << RecordSpan.new(
        index: index,
        row: ROWS[index],
        start_byte: offset,
        end_byte: offset + segment.bytesize,
        bytes: segment
      )
      offset += segment.bytesize
    end
    Artifact.new(bytes: bytes, spans: spans)
  end

  # The corresponding LF original: every CRLF pair becomes a single LF while
  # the lone CR inside the quoted field is untouched.
  def to_lf(bytes)
    bytes.gsub("\r\n".b, "\n".b)
  end

  # Fragment boundaries for the binary double.  One boundary falls inside the
  # UTF-8 sequence of SPLIT_CHAR (after its first byte) and another splits the
  # first embedded CRLF pair between its CR and LF bytes.
  def fragment_plan(crlf_bytes)
    char_offset = crlf_bytes.index(SPLIT_CHAR.b)
    raise "split character not found in fixture" unless char_offset
    marker_end = crlf_bytes.index("备注乙".b) + "备注乙".b.bytesize
    crlf_cr = marker_end
    cuts = [0, crlf_cr + 1, char_offset + 1, crlf_bytes.bytesize].sort.uniq
    { cuts: cuts, char_offset: char_offset, crlf_cr: crlf_cr }
  end

  # Quote-aware scan of raw CSV bytes returning [start, end) record ranges.
  # Double quotes protect commas and CR/LF that belong to a field.
  def scan_record_spans(data)
    ranges = []
    start = 0
    index = 0
    in_quotes = false
    while index < data.bytesize
      byte = data.getbyte(index)
      if in_quotes
        if byte == 0x22
          if data.getbyte(index + 1) == 0x22
            index += 2
          else
            in_quotes = false
            index += 1
          end
        else
          index += 1
        end
      elsif byte == 0x22
        in_quotes = true
        index += 1
      elsif byte == 0x0D && data.getbyte(index + 1) == 0x0A
        ranges << [start, index + 2]
        index += 2
        start = index
      elsif byte == 0x0A || byte == 0x0D
        ranges << [start, index + 1]
        index += 1
        start = index
      else
        index += 1
      end
    end
    ranges << [start, data.bytesize] if start < data.bytesize
    ranges
  end

  def byte_rows(rows)
    rows.map { |row| row.map { |field| field.b } }
  end

  # Exact retrlines callback sequence for the CRLF original.  Each entry is
  # [stripped_line_as_binary, raw_chunk_ended_with_lf?].  Callback 2 keeps the
  # lone CR; callback 3 is the empty continuation line; callback 5 is the
  # unterminated final record.
  def expected_text_callbacks
    [
      ["运单号,承运商,寄件人,收件人,备注".b, true],
      ["WB-20261208-0001,顺丰速运,杭州仓,上海虹桥,正常件".b, true],
      ["WB-20261208-0002,旧供方,文本通道,归档处,\"备注甲\r备注乙".b, true],
      ["".b, true],
      ["空续行后◆完\"".b, true],
      ["WB-20261208-0003,新供方,二进制,验收处,末行无行尾".b, false]
    ]
  end
end

# Local FTP supplier double.  Speaks just enough FTP on a real TCP control
# connection and opens a real active-mode data connection to the client's
# PORT endpoint.  It records the command log, every control reply it sends,
# and the exact data fragments it writes.
class LocalWaybillFtpDouble
  attr_reader :host, :port, :commands, :replies, :fragments, :server_error

  def initialize(payload, mode, final_code: "226",
                 final_message: "Transfer complete.", fragment_cuts: nil,
                 host: "127.0.0.1")
    @payload = payload.b
    @mode = mode
    @final_code = final_code
    @final_message = final_message
    @fragment_cuts = fragment_cuts
    @host = host
    @commands = []
    @replies = []
    @fragments = []
    @server_error = nil
    @server = TCPServer.new(@host, 0)
    @port = @server.addr[1]
    @thread = Thread.new { run_server }
  end

  def close
    @server.close rescue nil
    @thread.join(5) if @thread
    @thread.kill if @thread&.alive?
  end

  private

  def send_control(sock, line)
    @replies << line
    sock.print(line + "\r\n")
  end

  def run_server
    control = @server.accept
    @control = control
    control.setsockopt(Socket::SOL_SOCKET, Socket::SO_OOBINLINE, 1)
    begin
      handle_control(control)
    rescue StandardError => error
      @server_error = error
    ensure
      @control&.close rescue nil
      @server.close rescue nil
    end
  end

  # Runs the command/reply session on an already connected control socket.
  # Separated from TCP acceptance so the same double protocol can be exercised
  # over an in-process socket pair in restricted environments.
  def handle_control(control)
    send_control(control, "220 Local waybill FTP double ready")
    data_target = nil
    while (raw = control.gets)
      @commands << raw
      command, argument = raw.chomp.split(" ", 2)
      case command
      when "USER"
        send_control(control, "331 Please specify the password.")
      when "PASS"
        send_control(control, "230 Login successful.")
      when "TYPE"
        kind = argument&.strip == "A" ? "ASCII" : "Binary"
        send_control(control, "200 Switching to #{kind} mode.")
      when "PORT"
        data_target = parse_port(argument)
        send_control(control, "200 PORT command successful.")
      when "EPRT"
        data_target = parse_eprt(argument)
        send_control(control, "200 EPRT command successful.")
      when "RETR"
        name = argument.to_s.strip
        send_control(
          control,
          "150 Opening #{@mode == :binary ? "BINARY" : "TEXT"} mode data " \
          "connection for #{name} (#{@payload.bytesize} bytes)"
        )
        deliver_data(data_target)
        send_control(control, "#{@final_code} #{@final_message}")
      when "QUIT"
        send_control(control, "221 Goodbye.")
        break
      else
        send_control(control, "200 Command okay.")
      end
    end
  end

  def deliver_data(target)
    data = open_data_socket(target)
    begin
      data.setsockopt(Socket::SOL_SOCKET, Socket::SO_OOBINLINE, 1) if data.respond_to?(:setsockopt)
      pieces =
        if @fragment_cuts && @fragment_cuts.size >= 2
          @fragment_cuts.each_cons(2).map { |left, right| @payload[left...right] }
        else
          [@payload]
        end
      pieces.each do |piece|
        @fragments << piece
        data.write(piece)
      end
      data.shutdown(Socket::SHUT_WR) rescue nil
      data.read rescue nil # drain the client's shutdown/close
    ensure
      data.close rescue nil
    end
  end

  # The real double opens the active-mode data endpoint advertised by PORT.
  def open_data_socket(target)
    TCPSocket.new(target[0], target[1])
  end

  def parse_port(argument)
    parts = argument.to_s.strip.split(",")
    host = parts[0, 4].join(".")
    port = parts[4, 2].map(&:to_i).inject(0) { |acc, byte| (acc << 8) + byte }
    [host, port]
  end

  def parse_eprt(argument)
    match = argument.to_s.match(/\A\|(\d+)\|(.*?)\|(.*?)\|/)
    raise "bad EPRT argument: #{argument.inspect}" unless match
    [match[2], match[3].to_i]
  end
end

# The 回单 (transfer receipt / archive acknowledgement).  Completion is decided
# solely by the final control reply: only a 2xx code allows the receipt to be
# signed.  The comparison verdict keeps "normalized CSV equal" separate from
# "original bytes equal", and records what a text-only channel cannot prove.
class WaybillReceipt
  class IncompleteTransfer < StandardError; end

  attr_reader :supplier, :variant, :channel, :final_reply_code,
              :callbacks, :archive_bytes, :payload_bytes, :csv_rows,
              :span_ranges, :original_bytes, :original_verification,
              :notes, :control_log

  def initialize(supplier:, variant:, channel:, final_reply_code:, csv_rows:,
                 original_verification:, notes: [], callbacks: nil,
                 archive_bytes: nil, payload_bytes: nil, span_ranges: nil,
                 original_bytes: nil, control_log: nil)
    @supplier = supplier
    @variant = variant
    @channel = channel
    @final_reply_code = final_reply_code.to_s
    @csv_rows = csv_rows
    @original_verification = original_verification
    @notes = notes
    @callbacks = callbacks
    @archive_bytes = archive_bytes
    @payload_bytes = payload_bytes
    @span_ranges = span_ranges
    @original_bytes = original_bytes
    @control_log = control_log
  end

  def complete?
    @final_reply_code.start_with?("2")
  end

  def signed_receipt
    unless complete?
      raise IncompleteTransfer,
            "complete receipt unavailable: final control reply " \
            "#{@final_reply_code} did not confirm the transfer"
    end

    {
      supplier: @supplier,
      variant: @variant,
      channel: @channel,
      final_reply_code: @final_reply_code,
      complete: true,
      record_count: @csv_rows ? @csv_rows.size : nil,
      byte_count: @payload_bytes&.bytesize || @archive_bytes&.bytesize,
      span_count: @span_ranges&.size,
      original_verification: @original_verification,
      notes: @notes
    }
  end

  def compare_with(other)
    {
      callbacks_equal: @callbacks == other.callbacks,
      normalized_csv_equal: @csv_rows == other.csv_rows,
      archive_bytes_equal: @archive_bytes == other.archive_bytes,
      original_bytes_equal:
        if @original_bytes && other.original_bytes
          @original_bytes == other.original_bytes
        else
          nil # a text channel only evidences normalized values
        end,
      completion_equal: complete? == other.complete?
    }
  end
end

class CSVWaybillRoundtripTest < Test::Unit::TestCase
  def setup
    @default_passive = Net::FTP.default_passive
    Net::FTP.default_passive = false # active PORT doubles, like test_ftp.rb
    @artifact = WaybillCsvFixture.build_crlf_artifact
    @crlf = @artifact.bytes
    @lf = WaybillCsvFixture.to_lf(@crlf)
    @plan = WaybillCsvFixture.fragment_plan(@crlf)
  end

  def teardown
    Net::FTP.default_passive = @default_passive
  end

  def test_binary_supplier_preserves_split_utf8_and_quoted_crlf_byte_for_byte
    double = LocalWaybillFtpDouble.new(
      @crlf, :binary,
      final_code: "226",
      final_message: "Transfer complete.",
      fragment_cuts: @plan[:cuts]
    )
    ftp, control_log = connect_ftp(double)
    chunks = []
    begin
      ftp.retrbinary("RETR #{WaybillCsvFixture::WAYBILL_NAME}", 16) do |chunk|
        chunks << chunk.b
      end

      assert_equal "226", ftp.last_response_code
      assert_match(/get: 226 Transfer complete\./, control_log.string)
    ensure
      ftp.close if ftp
      double.close
    end

    received = chunks.join

    # The supplier double really fragmented the two sensitive sequences.
    assert_split_plan_was_executed(double)
    assert_equal @crlf, double.fragments.join

    # Re-read by original bytes: every byte, including split multibyte and
    # split CRLF sequences, is reassembled exactly.
    assert_equal @crlf, received
    assert_equal @crlf.bytesize, received.bytesize

    # Ruby CSV parses the preserved bytes into the exact waybill records;
    # the quoted field keeps its lone CR and its real CRLF/empty continuation.
    parsed_rows = CSV.parse(received, row_sep: "\r\n").map { |row| row.map(&:b) }
    assert_equal WaybillCsvFixture.byte_rows(WaybillCsvFixture::ROWS), parsed_rows
    assert_equal WaybillCsvFixture::TRICKY_NOTE.b, parsed_rows[2][4]
    assert_equal "备注甲\r备注乙\r\n\r\n空续行后◆完".b, parsed_rows[2][4]

    # Original record spans: the quote-aware scan of the received stream matches
    # the fixture's encoded spans, and each span slice is one parseable record.
    scanned_ranges = WaybillCsvFixture.scan_record_spans(received)
    assert_equal(
      @artifact.spans.map { |span| [span.start_byte, span.end_byte] },
      scanned_ranges
    )
    @artifact.spans.each do |span|
      slice = received[span.start_byte...span.end_byte]
      assert_equal span.bytes, slice
      span_rows = CSV.parse(slice, row_sep: "\r\n").map { |row| row.map(&:b) }
      assert_equal WaybillCsvFixture.byte_rows([span.row]), span_rows
    end

    # The real command path used binary retrieval over an active data port.
    assert_command_sequence(double, [
      /\AUSER waybill\z/,
      /\APASS manifest\z/,
      /\ATYPE I\z/,
      /\APORT \d{1,3}(?:,\d{1,3}){5}\z/,
      /\ARETR waybill\.csv\z/
    ])
    assert_includes double.replies, "226 Transfer complete."
    assert_nil double.server_error

    receipt = WaybillReceipt.new(
      supplier: "new-binary-supplier",
      variant: "crlf-original",
      channel: "retrbinary",
      final_reply_code: "226",
      csv_rows: parsed_rows,
      payload_bytes: received,
      span_ranges: scanned_ranges,
      original_bytes: received,
      original_verification: :byte_exact,
      control_log: control_log.string
    )
    acknowledgement = receipt.signed_receipt
    assert_equal "226", acknowledgement[:final_reply_code]
    assert_equal true, acknowledgement[:complete]
    assert_equal 4, acknowledgement[:record_count]
    assert_equal @crlf.bytesize, acknowledgement[:byte_count]
    assert_equal 4, acknowledgement[:span_count]
    assert_equal :byte_exact, acknowledgement[:original_verification]
  end

  def test_text_only_supplier_crlf_and_lf_emit_identical_callbacks
    crlf_double = LocalWaybillFtpDouble.new(
      @crlf, :text, final_code: "226", final_message: "Transfer complete."
    )
    lf_double = LocalWaybillFtpDouble.new(
      @lf, :text, final_code: "226", final_message: "Transfer complete."
    )

    crlf_ftp = nil
    lf_ftp = nil
    begin
      crlf_ftp, crlf_log, crlf_callbacks = run_text_transfer(crlf_double)
      lf_ftp, lf_log, lf_callbacks = run_text_transfer(lf_double)

      # Both originals traverse the text channel into the same callbacks,
      # including the per-line termination flags.
      assert_equal WaybillCsvFixture.expected_text_callbacks, crlf_callbacks
      assert_equal crlf_callbacks, lf_callbacks

      # The empty continuation line and the lone CR are actually readable.
      assert_equal ["".b, true], crlf_callbacks[3]
      assert_includes crlf_callbacks[2][0], "备注甲\r备注乙".b

      # The final record has no line ending: the last callback is flagged as
      # unterminated and carries the complete final record.
      assert_equal false, crlf_callbacks.last[1]
      assert_equal WaybillCsvFixture::ROW_TAIL.join(",").b, crlf_callbacks.last[0]
      assert_equal false, lf_callbacks.last[1]

      # Rebuilding the archive with the observed termination flags yields the
      # normalized LF artifact for both variants.
      crlf_archive = archive_from_callbacks(crlf_callbacks)
      lf_archive = archive_from_callbacks(lf_callbacks)
      assert_equal @lf, crlf_archive
      assert_equal @lf, lf_archive

      crlf_rows = CSV.parse(crlf_archive, row_sep: "\n").map { |row| row.map(&:b) }
      lf_rows = CSV.parse(lf_archive, row_sep: "\n").map { |row| row.map(&:b) }
      assert_equal WaybillCsvFixture.byte_rows(WaybillCsvFixture::TEXT_ROWS), crlf_rows
      assert_equal crlf_rows, lf_rows
      assert_equal "备注甲\r备注乙\n\n空续行后◆完".b, crlf_rows[2][4]

      # The two supplier originals are genuinely different byte artifacts and
      # their record spans shift by the five removed CR bytes.
      assert_not_equal @crlf, @lf
      assert_equal 5, @crlf.bytesize - @lf.bytesize
      assert_not_equal(
        WaybillCsvFixture.scan_record_spans(@crlf),
        WaybillCsvFixture.scan_record_spans(@lf)
      )

      crlf_receipt = text_receipt("old-text-only-supplier", "crlf-original",
                                  crlf_callbacks, crlf_archive, crlf_rows, crlf_log)
      lf_receipt = text_receipt("old-text-only-supplier", "lf-original",
                                lf_callbacks, lf_archive, lf_rows, lf_log)
      verdict = crlf_receipt.compare_with(lf_receipt)
      assert_equal true, verdict[:callbacks_equal]
      assert_equal true, verdict[:normalized_csv_equal]
      assert_equal true, verdict[:archive_bytes_equal]
      assert_equal true, verdict[:completion_equal]
      assert_nil verdict[:original_bytes_equal] # text channel cannot prove originals

      # The archive receipt states exactly what was read and what remains
      # unverifiable at the original-byte level.
      acknowledgement = crlf_receipt.signed_receipt
      assert_equal "226", acknowledgement[:final_reply_code]
      assert_equal 4, acknowledgement[:record_count]
      assert_equal :text_normalized_only, acknowledgement[:original_verification]
      assert_includes acknowledgement[:notes].join(" "), "CRLF"
      assert_nil crlf_receipt.original_bytes
      assert_nil lf_receipt.original_bytes

      # The real client parsed the final 226 control reply on both transfers.
      assert_match(/get: 226 Transfer complete\./, crlf_log.string)
      assert_match(/get: 226 Transfer complete\./, lf_log.string)

      assert_command_sequence(crlf_double, [
        /\AUSER waybill\z/,
        /\APASS manifest\z/,
        /\ATYPE I\z/,
        /\ATYPE A\z/,
        /\APORT \d{1,3}(?:,\d{1,3}){5}\z/,
        /\ARETR waybill\.csv\z/,
        /\ATYPE I\z/
      ])
      assert_command_sequence(lf_double, [
        /\AUSER waybill\z/,
        /\APASS manifest\z/,
        /\ATYPE I\z/,
        /\ATYPE A\z/,
        /\APORT \d{1,3}(?:,\d{1,3}){5}\z/,
        /\ARETR waybill\.csv\z/,
        /\ATYPE I\z/
      ])
      assert_nil crlf_double.server_error
      assert_nil lf_double.server_error
    ensure
      crlf_ftp.close if crlf_ftp
      lf_ftp.close if lf_ftp
      crlf_double.close
      lf_double.close
    end
  end

  def test_426_final_reply_after_full_binary_delivery_parses_csv_but_no_receipt
    double = LocalWaybillFtpDouble.new(
      @crlf, :binary,
      final_code: "426",
      final_message: "Connection closed; transfer aborted.",
      fragment_cuts: @plan[:cuts]
    )
    ftp, control_log = connect_ftp(double)
    chunks = []
    error = nil
    begin
      begin
        ftp.retrbinary("RETR #{WaybillCsvFixture::WAYBILL_NAME}", 16) do |chunk|
          chunks << chunk.b
        end
        flunk "expected Net::FTPTempError when the final reply is 426"
      rescue Net::FTPTempError => raised
        error = raised
      end
    ensure
      ftp.close if ftp
      double.close
    end

    # The complete CSV was delivered verbatim before the abort reply.
    received = chunks.join
    assert_equal @crlf, received
    assert_equal @crlf, double.fragments.join

    # Every record still parses from the received bytes.
    parsed_rows = CSV.parse(received, row_sep: "\r\n").map { |row| row.map(&:b) }
    assert_equal 4, parsed_rows.size
    assert_equal WaybillCsvFixture.byte_rows(WaybillCsvFixture::ROWS), parsed_rows

    # The 426 is the genuine final control reply processed by the client.
    assert_equal "426", error.message[0, 3]
    assert_match(/426 Connection closed; transfer aborted\./, error.message)
    assert_match(/get: 426 Connection closed; transfer aborted\./, control_log.string)
    assert_equal "426 Connection closed; transfer aborted.", double.replies.last

    receipt = WaybillReceipt.new(
      supplier: "new-binary-supplier",
      variant: "crlf-original",
      channel: "retrbinary",
      final_reply_code: "426",
      csv_rows: parsed_rows,
      payload_bytes: received,
      span_ranges: WaybillCsvFixture.scan_record_spans(received),
      original_bytes: received,
      original_verification: :byte_exact,
      notes: ["all CSV bytes and records arrived before the 426 abort reply"],
      control_log: control_log.string
    )
    assert_false receipt.complete?
    assert_raise(WaybillReceipt::IncompleteTransfer) do
      receipt.signed_receipt
    end
    assert_nil double.server_error
  end

  def test_426_after_text_callbacks_still_yields_all_lines_without_receipt
    double = LocalWaybillFtpDouble.new(
      @crlf, :text,
      final_code: "426",
      final_message: "Connection closed; transfer aborted."
    )
    ftp, control_log = connect_ftp(double)
    callbacks = []
    error = nil
    begin
      begin
        ftp.retrlines("RETR #{WaybillCsvFixture::WAYBILL_NAME}") do |line, terminated|
          callbacks << [line.b, terminated]
        end
        flunk "expected Net::FTPTempError when the final reply is 426"
      rescue Net::FTPTempError => raised
        error = raised
      end
    ensure
      ftp.close if ftp
      double.close
    end

    # All six physical callbacks (including the empty continuation line and the
    # unterminated final record) were delivered before the abort control reply.
    assert_equal WaybillCsvFixture.expected_text_callbacks, callbacks
    archive = archive_from_callbacks(callbacks)
    assert_equal @lf, archive
    rows = CSV.parse(archive, row_sep: "\n").map { |row| row.map(&:b) }
    assert_equal WaybillCsvFixture.byte_rows(WaybillCsvFixture::TEXT_ROWS), rows
    assert_equal false, callbacks.last[1]

    assert_equal "426", error.message[0, 3]
    assert_match(/get: 426 Connection closed; transfer aborted\./, control_log.string)
    assert_equal [@crlf], double.fragments

    receipt = WaybillReceipt.new(
      supplier: "old-text-only-supplier",
      variant: "crlf-original",
      channel: "retrlines",
      final_reply_code: "426",
      csv_rows: rows,
      callbacks: callbacks,
      archive_bytes: archive,
      original_verification: :text_normalized_only,
      notes: ["all callback lines were read before the 426 abort reply"],
      control_log: control_log.string
    )
    assert_false receipt.complete?
    assert_raise(WaybillReceipt::IncompleteTransfer) { receipt.signed_receipt }
    assert_nil double.server_error
  end

  private

  def connect_ftp(double)
    ftp = Net::FTP.new
    ftp.passive = false
    ftp.read_timeout = 15
    control_log = StringIO.new("".b)
    ftp.debug_mode = true
    ftp.debug_output = control_log
    ftp.connect("127.0.0.1", double.port)
    ftp.login("waybill", "manifest")
    [ftp, control_log]
  end

  def run_text_transfer(double)
    ftp, control_log = connect_ftp(double)
    callbacks = []
    ftp.retrlines("RETR #{WaybillCsvFixture::WAYBILL_NAME}") do |line, terminated|
      callbacks << [line.b, terminated]
    end
    [ftp, control_log, callbacks]
  end

  def archive_from_callbacks(callbacks)
    callbacks.map { |line, terminated| terminated ? line + "\n".b : line }.join
  end

  def text_receipt(supplier, variant, callbacks, archive, rows, control_log)
    WaybillReceipt.new(
      supplier: supplier,
      variant: variant,
      channel: "retrlines",
      final_reply_code: "226",
      csv_rows: rows,
      callbacks: callbacks,
      archive_bytes: archive,
      original_bytes: nil,
      original_verification: :text_normalized_only,
      notes: [
        "retrlines removes the wire line ending and reports whether the raw chunk ended with LF",
        "CRLF and LF terminators produce identical callbacks, so per-line terminator bytes are not provable",
        "the archived CSV is the LF-normalized reconstruction; original byte spans and CR bytes of CRLF breaks cannot be verified",
        "the lone CR inside a quoted field and the unterminated final record are directly observed in callbacks"
      ],
      control_log: control_log.string
    )
  end

  def assert_split_plan_was_executed(double)
    fragments = double.fragments
    assert_equal 3, fragments.size
    assert_equal @crlf, fragments.join

    char_offset = @plan[:char_offset]
    crlf_cr = @plan[:crlf_cr]

    # UTF-8 char ◆ = E2 97 86 is cut after its first byte: E2 ends fragment 1
    # (index 1) and 97 86 begins fragment 2 (index 2).
    assert_equal [0xE2, 0x97, 0x86], @crlf.bytes[char_offset, 3]
    assert_equal @crlf[char_offset, 1].b, fragments[1][-1]
    assert_equal @crlf[char_offset + 1, 2].b, fragments[2][0, 2]

    # The embedded CRLF pair 0D 0A is cut between CR and LF: CR is the last
    # byte of fragment 0 and LF is the first byte of fragment 1.
    assert_equal [0x0D, 0x0A], @crlf.bytes[crlf_cr, 2]
    assert_equal "\r".b, fragments[0][-1]
    assert_equal "\n".b, fragments[1][0, 1]
  end

  def assert_command_sequence(double, patterns)
    commands = double.commands.map { |command| command.strip }
    patterns.each_with_index do |pattern, index|
      assert_match(pattern, commands[index].to_s,
                   "command ##{index} mismatch: #{commands[index].inspect}")
    end
    assert_equal patterns.size, commands.size,
                 "unexpected command sequence: #{commands.inspect}"
  end
end
