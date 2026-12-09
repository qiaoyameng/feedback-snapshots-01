# frozen_string_literal: true

require 'stringio'
require 'tempfile'

# ============================================================================
# Reception acceptance regression — GSB1109-PERSONAL-63005
#
# This file is the reviewable acceptance contract for the two legacy quote
# ingestion ports (the pure-Ruby reader and the genuinely enabled native C
# reader) and their two CSV escaping dialects:
#
#   * legacy port A — quote_escaping: :backslash  (MySQL/Unix \" convention)
#       fixtures/acceptance/legacy_port_backslash_lf.csv   (LF, UTF-8)
#   * legacy port B — quote_escaping: :double_quotes (RFC 4180 "" convention)
#       fixtures/acceptance/legacy_port_doubled_crlf.csv   (CRLF, UTF-8)
#
# The scenarios below lock the behavior that the incident reports exposed:
#
#   1. '#' lines BETWEEN records are comments and never become rows; the SAME
#      '#' text embedded inside a compliant multiline quoted field is field
#      body, including when the continuation line starts with '#'. Assertions
#      compare exact field values and original row order — never column counts
#      alone (an earlier regression saw the right column count while the body
#      had been swallowed).
#   2. A real incoming piece truncated at an unclosed quoted field
#      (fixtures/acceptance/truncated_unclosed_two_rows.csv) rejects ONLY the
#      truncated logical row with its exact line range; the two complete rows
#      before it stay delivered under :collect/:skip and are already yielded
#      under the default :raise streaming block path.
#   3. Line endings (LF/CRLF/CR), escape bytes, quotes and UTF-8 sequences
#      placed exactly at underlying read/buffer block boundaries stay correct
#      on every source shape (seekable StringIO/File and buffered non-seekable
#      streams) and on both reader ports. This includes the regression for
#      guess_line_ending scanning a UTF-8 chunk split mid-codepoint
#      (ArgumentError: invalid byte sequence in UTF-8).
#   4. A long original read in chunks exposes the delivered range through
#      on_chunk / block indices in order and keeps the retained working set
#      bounded (the streaming path never accumulates every already-read row).
#
# Every matrix case runs twice — once with acceleration disabled (the Ruby
# parser) and once with acceleration enabled (the native C context parser).
# The C context is only executed when the extension is really loaded;
# otherwise it is skipped with an explicit reason, so a C-labeled run can
# never silently exercise the Ruby fallback. The first example prints the
# active reader port to the RSpec output (SMARTER_CSV_READER_PORT=...).
#
# Run (the spec self-enables the harness prebuilt bundle at
# .gsb/ruby-extension when present, so RUBYLIB is optional):
#
#   bundle exec rspec -Ilib -Ispec \
#     spec/features/acceptance/reception_regression_spec.rb
# ============================================================================

FIXTURE_DIR = File.expand_path('../../fixtures/acceptance', __dir__)
HARNESS_EXT_DIR = File.expand_path('../../../.gsb/ruby-extension', __dir__)

# The benchmark image ships a prebuilt native bundle outside the gem load
# path. Spec helpers load `smarter_csv` before this file, so (re)try the bundle
# explicitly once its directory is on $LOAD_PATH. In a normal gem checkout
# without .gsb/ this is a no-op and the native matrix skips honestly.
unless SmarterCSV.native_acceleration?
  if File.directory?(HARNESS_EXT_DIR)
    $LOAD_PATH.unshift(HARNESS_EXT_DIR)
    begin
      require 'smarter_csv/smarter_csv.bundle'
    rescue LoadError
      # Native port unavailable in this process; the :native_c matrix skips.
    end
  end
end

# Non-seekable, encoding-tagged stream shaped like a pipe / STDIN / compressed
# stream: SmarterCSV wraps it in PeekableIO and cannot rewind the source.
class AcceptanceBufferedSource
  def initialize(content, external_encoding: Encoding::UTF_8)
    @io = StringIO.new(content.to_s.b)
    @external_encoding = external_encoding
  end

  def read(num_bytes = nil)
    @io.read(num_bytes)
  end

  def gets(sep = $/, limit = nil)
    limit ? @io.gets(sep, limit) : @io.gets(sep)
  end

  def eof?
    @io.eof?
  end

  def close
    nil
  end

  def external_encoding
    @external_encoding
  end
end

# One matrix column: the two reader ports the acceptance contract compares.
ACCEPTANCE_PORTS = [
  { key: :ruby, label: 'Ruby reader (acceleration: false)', acceleration: false, native: false },
  { key: :native_c, label: 'Native C reader (acceleration: true)', acceleration: true, native: true },
].freeze

NATIVE_SKIP_REASON =
  'native C reader port is not enabled in this process ' \
  '(smarter_csv.bundle not loaded; set RUBYLIB=.gsb/ruby-extension or run via the GSB runtime)'.freeze

# Run a Reader to completion and return [reader, rows_or_nil, raised_or_nil].
def acceptance_run(input, options, port)
  opts = { verbose: :quiet, acceleration: port[:acceleration] }.merge(options)
  reader = SmarterCSV::Reader.new(input, opts)
  rows = nil
  raised = nil
  begin
    rows = reader.process
  rescue StandardError => e
    raised = e
  end
  [reader, rows, raised]
end

# Deep-equality normalizer that compares strings by raw bytes so an encoding
# tag difference on an in-memory source cannot masquerade as a parser divergence.
def acceptance_bnormalize(value)
  case value
  when String then value.b
  when Array then value.map { |element| acceptance_bnormalize(element) }
  when Hash then value.each_with_object({}) { |(key, val), memo| memo[key] = acceptance_bnormalize(val) }
  else value
  end
end

# Current resident set size in KiB for the calling process. Ruby 4 removed
# Process.getrusage from this runtime, so use /proc on Linux and `ps` on macOS.
def acceptance_rss_kb
  if File.exist?('/proc/self/status')
    line = File.read('/proc/self/status').each_line.find { |candidate| candidate.start_with?('VmRSS:') }
    return line[/\d+/].to_i if line
  end
  output = `ps -o rss= -p #{Process.pid} 2>/dev/null`
  output.strip.to_i
rescue StandardError
  0
end

RSpec.describe 'Reception acceptance regression (Ruby <-> native C, two escape dialects)' do
  # --------------------------------------------------------------------------
  # 0. Which reader port is actually executing? Visible in the regression log.
  # --------------------------------------------------------------------------
  describe 'reader-port visibility' do
    it 'reports the genuinely available reader port in the automated output' do
      port = SmarterCSV.reader_port
      native_methods = SmarterCSV::Parser.respond_to?(:parse_line_to_hash_ctx_c)
      bundle_candidates = [
        File.join(HARNESS_EXT_DIR, 'smarter_csv', 'smarter_csv.bundle'),
        File.expand_path('../../../lib/smarter_csv/smarter_csv.bundle', __dir__),
      ]
      bundle_path = bundle_candidates.find { |path| File.file?(path) }
      puts "\n[reception-regression] SMARTER_CSV_READER_PORT=#{port} " \
           "native_ctx_methods=#{native_methods} engine=#{RUBY_ENGINE}/#{RUBY_VERSION} " \
           "bundle=#{bundle_path || 'not-found'}"

      expect(%i[native_c ruby]).to include(port)
      expect(SmarterCSV.native_acceleration?).to eq(port == :native_c)

      # In the prepared benchmark workspace the harness extension directory is
      # present, so the native port MUST really come up — otherwise the C
      # matrix would be silently testing Ruby under a C label.
      if File.directory?(HARNESS_EXT_DIR)
        expect(port).to eq(:native_c), NATIVE_SKIP_REASON
      end
    end

    it 'runs the Ruby column through the Ruby parser and the C column through the C context' do
      ACCEPTANCE_PORTS.each do |port|
        next if port[:native] && !SmarterCSV.native_acceleration?

        reader, rows, error = acceptance_run(
          StringIO.new("id,name\n1,Alice\n2,Bob\n"),
          { col_sep: ',', row_sep: "\n" },
          port
        )
        expect(error).to be_nil
        expect(rows.map { |row| row[:name] }).to eq %w[Alice Bob]
        actual_path = reader.instance_variable_get(:@use_acceleration)
        if port[:native]
          expect(actual_path).to be(true), 'C-labeled run did not enter the C context parser'
        else
          expect(actual_path).to be(false), 'Ruby-labeled run unexpectedly used the C context'
        end
      end
    end
  end

  # --------------------------------------------------------------------------
  # 1. The two legacy quote ports: exact values, order, comments vs embedded #.
  # --------------------------------------------------------------------------
  describe 'two legacy quote ports with different escaping conventions' do
    let(:backslash_fixture) { File.join(FIXTURE_DIR, 'legacy_port_backslash_lf.csv') }
    let(:doubled_fixture) { File.join(FIXTURE_DIR, 'legacy_port_doubled_crlf.csv') }

    # Exact business contract of fixture A (backslash dialect, LF, UTF-8).
    let(:expected_backslash_rows) do
      [
        { ticket_id: 'P-A01', route: 'alpha', message: 'He said \\"hello\\" on the radio' },
        { ticket_id: 'P-A02', route: '#hash-in-unquoted-field', message: 'plain delivery' },
        {
          ticket_id: 'P-A03',
          route: 'beta',
          message: "first body line\n" \
                   '# legacy backslash-port comment: identical hash text inside field P-A03' \
                   "\nthird line: café ✓",
        },
        { ticket_id: 'P-A04', route: 'gamma', message: 'path C:\\data\\out and café \\"ok\\"' },
      ]
    end

    # Exact business contract of fixture B (doubled-quote dialect, CRLF, UTF-8).
    let(:expected_doubled_rows) do
      [
        { ticket_id: 'P-B01', route: 'route-one', message: 'She said "hi" today' },
        { ticket_id: 'P-B02', route: '#hash-in-unquoted-field', message: 'plain delivery' },
        {
          ticket_id: 'P-B03',
          route: 'route-two',
          message: "first body line\r\n" \
                   '# legacy doubled-quote port comment: same hash text lives in field P-B03' \
                   "\r\nthird line: é 😀",
        },
        { ticket_id: 'P-B04', route: 'route-four', message: 'Height 6"2" and café' },
      ]
    end

    ACCEPTANCE_PORTS.each do |port|
      context "using the #{port[:label]}" do
        before do
          skip NATIVE_SKIP_REASON if port[:native] && !SmarterCSV.native_acceleration?
        end

        it 'backslash port: keeps comment lines outside and the identical # text inside the multiline field' do
          reader, rows, error = acceptance_run(
            backslash_fixture,
            {
              quote_escaping: :backslash,
              comment_regexp: /\A#/,
              row_sep: "\n",
            },
            port
          )

          expect(error).to be_nil
          expect(reader.errors).to eq({})
          expect(reader.instance_variable_get(:@use_acceleration)).to eq(port[:acceleration])

          # Exact field values AND original row order — not just row/column counts.
          expect(rows).to eq(expected_backslash_rows)
          expect(rows.map { |row| row[:ticket_id] }).to eq %w[P-A01 P-A02 P-A03 P-A04]

          all_values = rows.flat_map(&:values)
          comment_text = '# legacy backslash-port comment: identical hash text inside field P-A03'
          # The standalone comment line is never delivered as a field value...
          expect(all_values).not_to include(comment_text)
          # ...while the identical text is preserved verbatim inside the real field.
          expect(rows[2][:message]).to include(comment_text)
          # The only delivered value starting with '#' is the genuine unquoted
          # field P-A02's route; the continuation hash is mid-field body.
          hash_leading_values = all_values.map(&:to_s).select { |value| value.start_with?('#') }
          expect(hash_leading_values).to eq(['#hash-in-unquoted-field'])
          # UTF-8 survives the whole path.
          expect(rows[2][:message]).to end_with('café ✓')
          expect(rows[2][:message].valid_encoding?).to be(true)
        end

        it 'doubled-quote port: RFC escaping, CRLF, embedded # continuation and UTF-8 are exact' do
          reader, rows, error = acceptance_run(
            doubled_fixture,
            {
              quote_escaping: :double_quotes,
              comment_regexp: /\A#/,
              row_sep: "\r\n",
            },
            port
          )

          expect(error).to be_nil
          expect(reader.errors).to eq({})
          expect(reader.instance_variable_get(:@use_acceleration)).to eq(port[:acceleration])

          expect(rows).to eq(expected_doubled_rows)
          expect(rows.map { |row| row[:ticket_id] }).to eq %w[P-B01 P-B02 P-B03 P-B04]

          comment_text = '# legacy doubled-quote port comment: same hash text lives in field P-B03'
          expect(rows[2][:message]).to include("\r\n#{comment_text}\r\n")
          expect(rows[2][:message]).to include('é 😀')
          expect(rows[1][:route]).to eq('#hash-in-unquoted-field')
          expect(rows[0][:message]).to eq('She said "hi" today')
          expect(rows[3][:message]).to eq('Height 6"2" and café')
        end

        it 'the :auto dialect resolves each legacy fixture to the same delivered contract' do
          # Fixture A contains backslash escapes: :auto tries backslash semantics.
          _, rows_a, error_a = acceptance_run(
            backslash_fixture,
            { quote_escaping: :auto, comment_regexp: /\A#/, row_sep: "\n" },
            port
          )
          expect(error_a).to be_nil
          expect(rows_a).to eq(expected_backslash_rows)

          # Fixture B has no backslash escaping (its \"? none) — :auto takes RFC.
          _, rows_b, error_b = acceptance_run(
            doubled_fixture,
            { quote_escaping: :auto, comment_regexp: /\A#/, row_sep: "\r\n" },
            port
          )
          expect(error_b).to be_nil
          expect(rows_b).to eq(expected_doubled_rows)
        end
      end
    end

    it 'Ruby and the genuinely enabled native C reader deliver byte-identical contracts for both ports' do
      skip NATIVE_SKIP_REASON unless SmarterCSV.native_acceleration?

      documents = [
        [backslash_fixture, { quote_escaping: :backslash, comment_regexp: /\A#/, row_sep: "\n" }],
        [doubled_fixture, { quote_escaping: :double_quotes, comment_regexp: /\A#/, row_sep: "\r\n" }],
      ]

      documents.each do |path, options|
        ruby_reader, ruby_rows, ruby_error = acceptance_run(path, options, ACCEPTANCE_PORTS[0])
        c_reader, c_rows, c_error = acceptance_run(path, options, ACCEPTANCE_PORTS[1])

        expect(ruby_reader.instance_variable_get(:@use_acceleration)).to be(false)
        expect(c_reader.instance_variable_get(:@use_acceleration)).to be(true)
        expect(acceptance_bnormalize([ruby_rows, ruby_error, ruby_reader.errors]))
          .to eq(acceptance_bnormalize([c_rows, c_error, c_reader.errors]))
      end
    end
  end

  # --------------------------------------------------------------------------
  # 2. Truncated incoming piece: exact rejection range, prior rows delivered.
  # --------------------------------------------------------------------------
  describe 'truncated file ending in an unclosed quoted field' do
    let(:truncated_fixture) { File.join(FIXTURE_DIR, 'truncated_unclosed_two_rows.csv') }

    ACCEPTANCE_PORTS.each do |port|
      context "on the #{port[:label]}" do
        before do
          skip NATIVE_SKIP_REASON if port[:native] && !SmarterCSV.native_acceleration?
        end

        it 'with on_bad_row: :collect delivers the two complete rows and records the exact rejection range' do
          reader, rows, error = acceptance_run(
            truncated_fixture,
            { on_bad_row: :collect },
            port
          )

          expect(error).to be_nil
          expect(rows).to eq([
            { ticket_id: 'T-001', subject: 'first complete row', payload: 'delivered-1' },
            { ticket_id: 'T-002', subject: 'second complete row', payload: 'delivered-2' },
          ])
          expect(rows.map { |row| row[:ticket_id] }).to eq %w[T-001 T-002]

          bad_rows = reader.errors[:bad_rows]
          expect(reader.errors[:bad_row_count]).to eq 1
          expect(bad_rows.size).to eq 1
          record = bad_rows.first
          # Header is physical line 1; T-001=2, T-002=3; the truncated row
          # starts on line 4 and is the last physical line (no final newline).
          expect(record[:csv_line_number]).to eq 4
          expect(record[:file_line_number]).to eq 4
          expect(record[:file_lines_consumed]).to eq 1
          expect(record[:error_class]).to eq SmarterCSV::MalformedCSV
          expect(record[:error_message]).to include('Unclosed quoted field')
          expect(record[:raw_logical_line]).to eq('T-003,truncated incoming,"unterminated # body')
        end

        it 'with on_bad_row: :skip keeps the two complete rows and counts exactly one bad row' do
          reader, rows, error = acceptance_run(
            truncated_fixture,
            { on_bad_row: :skip },
            port
          )

          expect(error).to be_nil
          expect(rows.map { |row| row[:ticket_id] }).to eq %w[T-001 T-002]
          expect(reader.errors[:bad_row_count]).to eq 1
          expect(reader.errors).not_to have_key(:bad_rows)
        end

        it 'with the default :raise streaming block the two prior rows are already yielded before the rejection' do
          yielded = []
          reader = SmarterCSV::Reader.new(truncated_fixture, verbose: :quiet, acceleration: port[:acceleration])
          expect do
            reader.process { |row_array, _index| yielded.concat(row_array) }
          end.to raise_error(SmarterCSV::MalformedCSV, /Unclosed quoted field/)

          # Row-by-row block mode hands each complete record to the caller
          # immediately; the truncated row must not retroactively remove them.
          expect(yielded.map { |row| row[:ticket_id] }).to eq %w[T-001 T-002]
        end

        it 'attributes a multi-line unclosed row to its exact starting range while keeping earlier rows' do
          # The truncated field itself spans two physical lines, the second a
          # '#' continuation (hash is body while the quote remains open).
          csv = "id,name\n" \
                "1,complete-one\n" \
                "2,complete-two\n" \
                "3,\"truncated start\n" \
                "# still inside the open field at EOF"

          reader = SmarterCSV::Reader.new(StringIO.new(csv), verbose: :quiet,
                                                           acceleration: port[:acceleration],
                                                           on_bad_row: :collect)
          rows = reader.process
          expect(rows.map { |row| row[:id] }).to eq [1, 2]

          record = reader.errors[:bad_rows].first
          expect(record[:csv_line_number]).to eq 4
          expect(record[:file_line_number]).to eq 4
          expect(record[:file_lines_consumed]).to eq 2
          expect(record[:raw_logical_line]).to eq(
            "3,\"truncated start\n# still inside the open field at EOF"
          )
        end
      end
    end

    it 'both reader ports agree on the delivered rows and the rejection range' do
      skip NATIVE_SKIP_REASON unless SmarterCSV.native_acceleration?

      options = { on_bad_row: :collect }
      ruby_reader, ruby_rows, ruby_error = acceptance_run(truncated_fixture, options, ACCEPTANCE_PORTS[0])
      c_reader, c_rows, c_error = acceptance_run(truncated_fixture, options, ACCEPTANCE_PORTS[1])

      expect(ruby_error).to be_nil
      expect(c_error).to be_nil
      expect(ruby_reader.instance_variable_get(:@use_acceleration)).to be(false)
      expect(c_reader.instance_variable_get(:@use_acceleration)).to be(true)
      expect(acceptance_bnormalize(ruby_rows)).to eq(acceptance_bnormalize(c_rows))
      expect(acceptance_bnormalize(ruby_reader.errors)).to eq(acceptance_bnormalize(c_reader.errors))
    end
  end

  # --------------------------------------------------------------------------
  # 3. Block-boundary matrix: line endings / escapes / quotes / UTF-8 at edges.
  # --------------------------------------------------------------------------
  describe 'special bytes exactly at underlying read/buffer boundaries' do
    # A small well-formed corpus exercising every ingredient from the report.
    BOUNDARY_CORPUS = <<~CSV
      id,kind,text
      1,hash-multiline,"line-one
      # hash continuation identical in spirit to a comment
      line-three café ✓"
      # standalone comment
      2,backslash,"say \\"hi\\" and a path C:\\data"
      3,doubled,"quote ""pair"" and é 😀"
      4,mixed-eol,"a\r
      # crlf-style hash\r
      b"
      5,plain,ok
    CSV

    # Runs one boundary case and returns a structured outcome so a raised
    # parser error can be asserted without interpolating .message on rows.
    def run_boundary(source, options, acceleration)
      reader = SmarterCSV::Reader.new(source, { verbose: :quiet, acceleration: acceleration }.merge(options))
      rows = reader.process
      { reader: reader, rows: rows, error: nil }
    rescue StandardError => e
      { reader: reader, rows: nil, error: e }
    end

    it 'matches the seekable StringIO oracle through public buffer sizes on a non-seekable stream' do
      [true, false].each do |acceleration|
        oracle = run_boundary(StringIO.new(BOUNDARY_CORPUS), {
          col_sep: ',', row_sep: "\n", comment_regexp: /\A#/,
        }, acceleration)
        expect(oracle[:error]).to be_nil

        [4_096, 8_192, 16_384, 65_536].each do |buffer_size|
          source = AcceptanceBufferedSource.new(BOUNDARY_CORPUS)
          outcome = run_boundary(source, {
            col_sep: ',', row_sep: "\n", comment_regexp: /\A#/,
            buffer_size: buffer_size,
          }, acceleration)
          expect(outcome[:error]).to be_nil
          expect(acceptance_bnormalize(outcome[:rows])).to eq(acceptance_bnormalize(oracle[:rows]))
        end
      end
    end

    it 'survives adversarial tiny chunk sizes (stubbed floors) with full content parity' do
      stub_const('SmarterCSV::PeekableIO::MIN_BUFFER_SIZE', 1)
      stub_const('SmarterCSV::AutoDetection::MIN_AUTO_ROW_SEP_CHARS', 1)

      [true, false].each do |acceleration|
        oracle = run_boundary(StringIO.new(BOUNDARY_CORPUS), {
          col_sep: ',', row_sep: "\n", comment_regexp: /\A#/,
        }, acceleration)
        expect(oracle[:error]).to be_nil

        [1, 2, 3, 4, 7, 8, 9, 13, 16, 31, 64, 128].each do |chunk_size|
          source = AcceptanceBufferedSource.new(BOUNDARY_CORPUS)
          outcome = run_boundary(source, {
            col_sep: ',', row_sep: "\n", comment_regexp: /\A#/,
            buffer_size: chunk_size, auto_row_sep_chars: chunk_size,
          }, acceleration)
          if outcome[:error]
            raise "tiny bs=#{chunk_size} accel=#{acceleration} raised " \
                  "#{outcome[:error].class}: #{outcome[:error].message}\n" \
                  "#{outcome[:error].backtrace&.first(8)&.join("\n")}"
          end
          expect(acceptance_bnormalize(outcome[:rows])).to eq(acceptance_bnormalize(oracle[:rows])),
                                                            "divergence at bs=#{chunk_size} accel=#{acceleration}"
        end
      end
    end

    it 'auto row-separator detection is byte-safe when UTF-8 splits at a 512-byte read edge (regression)' do
      # Public-valid options only (auto_row_sep_chars floor is 512, buffer
      # floor 4096). The lead byte of é (0xC3) is the 512th byte of the first
      # detection chunk (offset 511); the continuation byte follows. Before the
      # byte-safety fix in AutoDetection#guess_line_ending the fast counting
      # path raised ArgumentError: invalid byte sequence in UTF-8 on the
      # PeekableIO re-tagged chunk.
      edge_doc = "a,b\n" + ('x' * 507) + "\xC3\xA9\nrow1,val1\nrow2,val2\n"
      expected_size = "a,b\n".bytesize + 507 + 2 + 1 +
                      "row1,val1\n".bytesize + "row2,val2\n".bytesize
      expect(edge_doc.bytesize).to eq(expected_size)
      expect(edge_doc.getbyte(511)).to eq(0xC3)
      expect(edge_doc.getbyte(512)).to eq(0xA9)

      [true, false].each do |acceleration|
        source = AcceptanceBufferedSource.new(edge_doc)
        outcome = run_boundary(source, {
          col_sep: ',', row_sep: :auto,
          auto_row_sep_chars: 512, buffer_size: 4_096,
        }, acceleration)

        expect(outcome[:error]).to be_nil
        result = outcome[:rows]
        expect(result.size).to eq(3)
        long_value = result[0][:a]
        expect(long_value).to eq(('x' * 507) + 'é')
        expect(long_value.bytesize).to eq(509)
        expect(long_value.valid_encoding?).to be(true)
        expect(result[1]).to eq(a: 'row1', b: 'val1')
        expect(result[2]).to eq(a: 'row2', b: 'val2')
      end
    end

    it 'auto detection stays correct when a UTF-8 sequence splits at the 4096-byte edge' do
      stub_const('SmarterCSV::PeekableIO::MIN_BUFFER_SIZE', 1)
      stub_const('SmarterCSV::AutoDetection::MIN_AUTO_ROW_SEP_CHARS', 1)

      # Lead byte of é lands at offset 4095 (the 4096th byte of the chunk).
      edge_doc = "a,b\n" + ('x' * (4_096 - 4 - 1)) + "\xC3\xA9\nr1,v1\nr2,v2\n"
      expect(edge_doc.getbyte(4_095)).to eq(0xC3)
      expect(edge_doc.getbyte(4_096)).to eq(0xA9)

      [true, false].each do |acceleration|
        source = AcceptanceBufferedSource.new(edge_doc)
        outcome = run_boundary(source, {
          col_sep: ',', row_sep: :auto,
          auto_row_sep_chars: 4_096, buffer_size: 4_096,
        }, acceleration)
        expect(outcome[:error]).to be_nil
        result = outcome[:rows]
        expect(result.size).to eq(3)
        expect(result[0][:a]).to eq(('x' * 4_091) + 'é')
        expect(result[0][:a].valid_encoding?).to be(true)
        expect(result[1]).to eq(a: 'r1', b: 'v1')
      end
    end

    it 'the 4096-edge UTF-8 document through a real seekable Tempfile is correct on both ports' do
      # Same split-codepoint edge as the buffered case above, but delivered via
      # a real file path (seekable File handle + native IO reads).
      edge_doc = "a,b\n" + ('x' * (4_096 - 4 - 1)) + "\xC3\xA9\nr1,v1\nr2,v2\n"
      expect(edge_doc.getbyte(4_095)).to eq(0xC3)
      expect(edge_doc.getbyte(4_096)).to eq(0xA9)
      Tempfile.open(['acceptance-edge', '.csv']) do |tempfile|
        tempfile.binmode
        tempfile.write(edge_doc.b)
        tempfile.flush
        [true, false].each do |acceleration|
          outcome = run_boundary(tempfile.path, {
            col_sep: ',', row_sep: :auto, auto_row_sep_chars: 4_096,
          }, acceleration)
          expect(outcome[:error]).to be_nil
          result = outcome[:rows]
          expect(result.size).to eq(3)
          expect(result[0][:a]).to eq(('x' * 4_091) + 'é')
          expect(result[0][:a].valid_encoding?).to be(true)
          expect(result[1]).to eq(a: 'r1', b: 'v1')
          expect(result[2]).to eq(a: 'r2', b: 'v2')
          expect(outcome[:reader]).to be_a(SmarterCSV::Reader)
        end
      end
    end
  end

  # --------------------------------------------------------------------------
  # 4. Long original chunked: delivered range visible in time, bounded memory.
  # --------------------------------------------------------------------------
  describe 'chunked delivery of a long original' do
    let(:ledger_fixture) { File.join(FIXTURE_DIR, 'long_delivery_ledger_lf.csv') }
    let(:row_count) { 320 }
    let(:chunk_size) { 37 }

    ACCEPTANCE_PORTS.each do |port|
      context "on the #{port[:label]}" do
        before do
          skip NATIVE_SKIP_REASON if port[:native] && !SmarterCSV.native_acceleration?
        end

        it 'reports every delivered range through on_chunk and yields rows in original order' do
          hook_ledgers = []
          block_ranges = []
          block_sizes = []
          max_live_chunk = 0

          reader = SmarterCSV::Reader.new(ledger_fixture,
                                           verbose: :quiet,
                                           acceleration: port[:acceleration],
                                           chunk_size: chunk_size,
                                           on_chunk: lambda { |info|
                                             hook_ledgers << info.dup
                                             # The delivered range is inspectable
                                             # at hook time, before the block runs.
                                             expect(info[:chunk_number]).to eq(hook_ledgers.size)
                                           })

          reader.process do |chunk, chunk_index|
            seqs = chunk.map { |row| row[:seq] }
            block_ranges << seqs
            block_sizes << chunk.size
            max_live_chunk = [max_live_chunk, chunk.size].max
            # The reused chunk array must never hold more than chunk_size rows.
            expect(chunk.size).to be <= chunk_size
          end

          expected_sizes = Array.new(row_count / chunk_size, chunk_size) + [row_count % chunk_size]
          expect(expected_sizes).to eq([37, 37, 37, 37, 37, 37, 37, 37, 24])
          expect(block_sizes).to eq(expected_sizes)

          # Each block carries the exact contiguous delivered range...
          expected_ranges = expected_sizes.each_with_object([]) do |size, memo|
            start = memo.flatten.size + 1
            memo << (start...(start + size)).to_a
          end
          expect(block_ranges).to eq(expected_ranges)
          expect(block_ranges.flatten).to eq((1..row_count).to_a)

          # ...and the on_chunk ledger mirrors those ranges with cumulative
          # counters (csv_line_count includes the single header line here).
          expect(hook_ledgers.map { |info| info[:chunk_number] }).to eq((1..9).to_a)
          expect(hook_ledgers.map { |info| info[:rows_in_chunk] }).to eq(expected_sizes)
          cumulative = expected_sizes.each_with_object([]) do |size, memo|
            memo << (memo.empty? ? size : memo.last + size)
          end
          expect(hook_ledgers.map { |info| info[:total_rows_so_far] }).to eq(cumulative.map { |count| count + 1 })

          # Block (streaming) mode never accumulates the whole result on Reader.
          expect(reader.result).to eq([])
          expect(max_live_chunk).to eq(chunk_size)
        end

        it 'keeps exact special-field content across chunk boundaries' do
          delivered = []
          SmarterCSV.each_chunk(ledger_fixture, chunk_size: 50, acceleration: port[:acceleration],
                                                  verbose: :quiet) do |chunk|
            delivered.concat(chunk)
          end
          expect(delivered.size).to eq(row_count)
          expect(delivered.map { |row| row[:seq] }).to eq((1..row_count).to_a)

          by_seq = delivered.to_h { |row| [row[:seq], row] }
          expect(by_seq[11][:note]).to eq('hash #0011 delivered')
          expect(by_seq[13][:note]).to eq('doubled "quote" #0013')
          expect(by_seq[19][:note]).to eq('café-0019')
          expect(by_seq[319][:note]).to eq('hash #0319 delivered')
          expect(by_seq[320][:label]).to eq('ledger-0320')
        end
      end
    end

    it 'streaming chunked processing retains far fewer live objects than full-result accumulation' do
      skip 'Process.fork unavailable' unless Process.respond_to?(:fork)

      rows = 100_000
      tempfile = Tempfile.open(['acceptance-memory', '.csv'])
      begin
        tempfile.binmode
        buffer = +"seq,label,note\n"
        (1..rows).each do |i|
          buffer << "#{i},ledger-%06d,note body with payload #{i % 97} #{'x' * 24}\n" % i
        end
        tempfile.write(buffer)
        tempfile.flush
        path = tempfile.path

        # Runs one mode in a fresh forked child and returns
        # [live_slots_after_gc, heap_pages, rss_kb, retained_rows].
        # The accumulating child keeps the full chunk result live; the streaming
        # child discards each chunk as the consumer returns. Forking gives both
        # modes the same inherited RSpec/ruby baseline, so the delta is exactly
        # the retained CSV working set. GC live slots are a deterministic
        # retention measure that does not depend on ps/getrusage availability.
        measure_in_child = lambda do |mode|
          read_pipe, write_pipe = IO.pipe
          pid = Process.fork do
            read_pipe.close
            retained = 0
            begin
              if mode == :stream
                SmarterCSV::Reader.new(path, chunk_size: 250, acceleration: true, verbose: :quiet)
                  .each_chunk { |chunk, _index| retained += chunk.size }
              else
                accumulated = SmarterCSV.process(path, chunk_size: 250, acceleration: true, verbose: :quiet)
                retained = accumulated.flatten.size
                GC.start # make sure only the intentionally retained result stays
              end
              GC.start
              GC.start
              stats = GC.stat
              live_slots = stats[:heap_live_slots] || stats[:heap_live_num]
              rss_kb = acceptance_rss_kb
              write_pipe.write([live_slots, stats[:heap_allocated_pages], rss_kb, retained].pack('QQQQ'))
            ensure
              write_pipe.close
              exit!(0)
            end
          end
          write_pipe.close
          raw = read_pipe.read(32)
          read_pipe.close
          Process.wait(pid)
          raw ? raw.unpack('QQQQ') : [0, 0, 0, 0]
        end

        stream_live, stream_pages, stream_rss, stream_rows = measure_in_child.call(:stream)
        accumulate_live, accumulate_pages, accumulate_rss, accumulate_rows = measure_in_child.call(:accumulate)
        puts "\n[reception-regression] retention contrast rows=#{rows}: " \
             "stream live_slots=#{stream_live} pages=#{stream_pages} rss_kb=#{stream_rss} " \
             "(consumed #{stream_rows}); accumulate live_slots=#{accumulate_live} " \
             "pages=#{accumulate_pages} rss_kb=#{accumulate_rss} (retained #{accumulate_rows})"

        expect(stream_rows).to eq(rows)
        expect(accumulate_rows).to eq(rows)
        expect(stream_live).to be_positive
        expect(accumulate_live).to be_positive
        # Each retained row contributes at least its Hash slot (in practice ~3
        # slots/row with its strings). The accumulating path must therefore hold
        # on to well over `rows` additional live slots versus the stream path.
        expect(accumulate_live - stream_live).to be > rows
        expect(accumulate_pages).to be > stream_pages
        # When an RSS probe is available (Linux /proc or macOS ps) the same
        # direction must hold; environments without a probe report 0 and skip only
        # this secondary check rather than the deterministic retention assertion.
        if stream_rss.positive? && accumulate_rss.positive?
          expect(stream_rss).to be < accumulate_rss
        end
      ensure
        tempfile.close
        tempfile.unlink
      end
    end
  end
end
