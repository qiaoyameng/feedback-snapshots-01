# frozen_string_literal: true

require 'json'
require 'fileutils'

# VendorLedger registers supplier delivery CSVs whose wide layout reuses the same
# printed header for different physical columns (e.g. two "March" columns carrying
# 2024-03 and 2025-03). A sidecar manifest, signed by physical column position, is
# the only trusted mapping between a column and its actual period/unit — duplicate
# header names are never matched by name.
#
# The ledger stores one long-form record per
#   supplier + contract + actual period + unit
# and keeps the full version history of every cell (confirmed, superseded,
# conflicted, late duplicate, blank/missing arrivals) on disk as JSON. Once a batch
# is acknowledged, its confirmed contracts leave resident memory entirely; only a
# compact key/version marker stays so a late old version cannot be resurrected.
# Values and history of acknowledged contracts are verified by re-reading the JSON
# store or the finished long-table CSV, never from an accumulating in-memory cache.
module SmarterCSV
  class VendorLedger
    class Error < StandardError; end
    class ManifestError < Error; end

    # Status vocabulary used both in the JSON store and the receipts:
    #   confirmed       — the currently authoritative record for the key
    #   superseded      — replaced by a later signed version, retained for audit
    #   conflicted      — same signed version delivered a different value; old confirmed value stays
    #   late_duplicate  — an older version arriving after a newer one was confirmed
    #   blank_received  — blank/missing cell arrived against a confirmed value; never overrides it
    #   archived        — confirmed and acknowledged, evicted from resident memory
    STATUSES = %w[confirmed superseded conflicted late_duplicate blank_received archived].freeze
    CELL_STATES = %w[value zero blank missing].freeze
    KEY_SEP = "\u001f"

    READ_OPTIONS = {
      headers_in_file: false,            # headers are taken from the signed manifest, never from names
      remove_empty_values: false,        # keep "" so blank stays distinguishable from a missing column
      remove_zero_values: false,         # keep 0 — an effective zero is a real delivery
      convert_values_to_numeric: false,  # classify raw strings first, numeric coercion happens explicitly
      downcase_header: false,
      strings_as_keys: false,
      verbose: :quiet,
      with_line_numbers: true,
    }.freeze

    attr_reader :store_path, :conflicts

    def initialize(store_path)
      @store_path = store_path
      @entries = {}        # resident key => { confirmed: Record|nil, records: [Record] }
      @version_floor = {}  # resident key => { version:, batch_id: } marker after acknowledgement
      @reactivated_keys = [] # evicted keys that received a newer correction and re-entered memory
      @conflicts = []      # duplicate-value disputes with both sources spelled out
      @acknowledged = {}   # batch_id => true once a receipt was issued and memory released
      @batch_index = {}    # batch_id => { file:, rows:, at: } provenance of seen batches
      FileUtils.mkdir_p(File.dirname(File.expand_path(store_path)))
      load_store!
    end

    # Reopens a finished ledger from its JSON artifact. Evicted contract values are
    # deliberately NOT hydrated into resident memory; only the version markers and
    # the still-active entries come back.
    def self.reopen(store_path)
      raise Error, "store not found: #{store_path}" unless File.file?(store_path)

      allocate.tap { |ledger| ledger.send(:init_from_disk!, store_path) }
    end

    # A manifest binds every physical column position to either a key field or a
    # signed measure period/unit. Columns the supplier did not get signed
    # (signed: false) are read for the receipt but never registered.
    class Manifest
      attr_reader :batch_id, :issued_at, :source_file, :columns

      def initialize(hash)
        raw = hash.is_a?(String) ? JSON.parse(hash) : hash
        @batch_id = raw.fetch('batch_id')
        @issued_at = raw.fetch('issued_at')
        @source_file = raw.fetch('file')
        @columns = raw.fetch('columns').map { |col| col.transform_keys(&:to_sym) }
        validate!
      end

      def self.load(path)
        new(JSON.parse(File.read(path)))
      end

      def key_columns
        @columns.select { |col| col[:kind] == 'key' }
      end

      def measure_columns
        @columns.select { |col| col[:kind] == 'measure' }
      end

      def signed_measure_columns
        measure_columns.select { |col| col[:signed] != false }
      end

      def width
        @columns.map { |col| col[:position] }.max
      end

      private

      def validate!
        positions = @columns.map { |col| col[:position] }
        raise ManifestError, 'column positions must be unique and 1-based' unless positions.sort == (1..positions.size).to_a

        key_fields = key_columns.map { |col| col[:key_field] }
        %w[supplier contract].each do |required|
          raise ManifestError, "missing key column #{required}" unless key_fields.include?(required)
        end

        signed_measure_columns.each do |col|
          raise ManifestError, "position #{col[:position]} missing period" if col[:period].to_s.empty?
          raise ManifestError, "position #{col[:position]} missing unit" if col[:unit].to_s.empty?
        end
      end
    end

    Record = Struct.new(:supplier, :contract, :period, :unit, :raw_value, :value, :state,
                        :status, :batch_id, :seq, :issued_at, :source, :replaces, keyword_init: true) do
      def key
        [supplier, contract, period, unit]
      end

      def version
        [issued_at.to_s, seq.to_i]
      end

      def newer_than?(other_version)
        (version <=> other_version) == 1
      end

      def to_h
        {
          'supplier' => supplier, 'contract' => contract, 'period' => period, 'unit' => unit,
          'raw_value' => raw_value, 'value' => value, 'state' => state, 'status' => status,
          'batch_id' => batch_id, 'seq' => seq, 'issued_at' => issued_at,
          'source' => source, 'replaces' => replaces,
        }
      end

      def self.from_h(hash)
        return hash if hash.is_a?(Record)

        new(hash.transform_keys(&:to_sym))
      end
    end

    # Streams one delivery batch through SmarterCSV in chunks and registers every
    # signed measure cell. Returns a processing report, including the three distinct
    # exceptional cell classes (blank / missing / zero) and correction counts.
    def apply_batch(csv_path, manifest, chunk_size: 100, on_start: nil, on_chunk: nil)
      manifest = Manifest.load(manifest) if manifest.is_a?(String)
      headers = (1..manifest.width).map { |idx| :"column_#{idx}" }
      options = READ_OPTIONS.merge(user_provided_headers: headers, chunk_size: chunk_size)
      options[:on_start] = on_start if on_start
      options[:on_chunk] = on_chunk if on_chunk

      report = { batch_id: manifest.batch_id, chunk_size: chunk_size, rows: 0,
                 registered: 0, confirmed_new: 0, superseded: 0, conflicts: 0,
                 late_duplicates: 0, value: 0, blank: 0, missing: 0, zero: 0, unsigned: 0,
                 chunks: 0 }
      @reactivated_keys = []
      batch_seen = {} # key => Record already seen in THIS batch — same-version conflict detection

      SmarterCSV.process(csv_path, options) do |chunk|
        report[:chunks] += 1
        chunk.each do |row|
          next if row[:csv_line_number] == 1 # printed header row; the signed manifest owns column meaning

          report[:rows] += 1
          keys = extract_keys(row, manifest)
          manifest.measure_columns.each do |col|
            state = cell_state(row, col, manifest.width)
            if col[:signed] == false
              report[:unsigned] += 1
              next
            end
            report[state.to_sym] += 1 if CELL_STATES.include?(state)
            register_cell(keys, col, state, csv_path, row, manifest, batch_seen, report)
          end
        end
      end

      @batch_index[manifest.batch_id] = { 'file' => csv_path, 'rows' => report[:rows], 'at' => manifest.issued_at }
      persist!
      report
    end

    # Builds the wide receipt: original physical column order and the duplicated
    # printed headers are reproduced verbatim, blank cells stay empty, missing
    # columns are flagged in the sidecar report, and every cell carries its source.
    def build_receipt(csv_path, manifest, output_dir:)
      manifest = Manifest.load(manifest) if manifest.is_a?(String)
      FileUtils.mkdir_p(output_dir)
      rows = read_positional_rows(csv_path, manifest)
      base = File.basename(csv_path, '.*')

      wide_path = File.join(output_dir, "receipt_#{base}.csv")
      File.open(wide_path, 'w') do |f|
        f.puts(manifest.columns.map { |col| csv_quote(col[:header]) }.join(','))
        rows.each do |row|
          last_present = row[:cells].select { |_position, cell| cell[:present] }.keys.max || 0
          line = manifest.columns.select { |col| col[:position] <= last_present }.map do |col|
            csv_quote(row[:cells][col[:position]][:raw].to_s)
          end
          f.puts(line.join(','))
        end
      end

      cells = rows.flat_map do |row|
        manifest.columns.map do |col|
          cell = row[:cells][col[:position]]
          entry = col[:kind] == 'measure' ? find_active_entry(row[:keys], col) : nil
          {
            'batch_id' => manifest.batch_id,
            'csv_line' => row[:csv_line],
            'position' => col[:position],
            'printed_header' => col[:header],
            'kind' => col[:kind],
            'period' => col[:period],
            'unit' => col[:unit],
            'signed' => col[:signed] != false,
            'raw_value' => cell[:present] ? cell[:raw] : nil,
            'state' => receipt_cell_state(cell, manifest.width, col[:position]),
            'ledger_status' => entry&.dig('status'),
            'source' => { 'file' => File.basename(csv_path), 'csv_line' => row[:csv_line], 'position' => col[:position] },
          }
        end
      end

      exceptions = cells.select { |c| c['kind'] == 'measure' && %w[blank missing zero].include?(c['state']) }
                        .group_by { |c| c['state'] }
                        .transform_values { |list| list.map { |c| c.slice('csv_line', 'position', 'period', 'unit', 'raw_value') } }

      cell_path = File.join(output_dir, "receipt_#{base}_cells.json")
      exception_path = File.join(output_dir, "receipt_#{base}_exceptions.json")
      File.write(cell_path, JSON.pretty_generate(cells))
      File.write(exception_path, JSON.pretty_generate(exceptions))
      { wide: wide_path, cells: cell_path, exception_file: exception_path, rows: rows.size, exceptions: exceptions }
    end

    # Long-form artifact: one confirmed record per supplier/contract/period/unit.
    # Active records come from resident memory; acknowledged records are read back
    # from the on-disk store during this one pass and are never cached in memory.
    def export_long_table(path)
      FileUtils.mkdir_p(File.dirname(File.expand_path(path)))
      SmarterCSV.generate(path, headers: long_table_headers, discover_headers: false) do |writer|
        each_active_confirmed { |record| writer << long_row(record) }
        each_evicted_confirmed { |hash| writer << long_row(Record.from_h(hash)) }
      end
      path
    end

    # Acknowledges a batch and releases its confirmed contracts from resident
    # memory. The full entries are flushed to the on-disk store first; afterwards
    # only a compact key/version marker remains in memory.
    def acknowledge(batch_id)
      @reactivated_keys = []
      released = 0
      newly_evicted = {}
      @entries.each do |key, entry|
        record = entry[:confirmed]
        next unless record && record.batch_id == batch_id

        entry[:records].each { |candidate| candidate.status = 'archived' if candidate.status == 'confirmed' && candidate.batch_id == batch_id }
        store_key = encode_key(key)
        newly_evicted[store_key] = {
          'confirmed' => record.to_h,
          'records' => entry[:records].map(&:to_h),
        }
        @version_floor[key] = { 'version' => record.version, 'batch_id' => record.batch_id }
        released += 1
      end
      @entries.reject! { |key, _| newly_evicted.key?(encode_key(key)) }
      @acknowledged[batch_id] = true
      persist!(newly_evicted)
      released
    end

    def acknowledged?(batch_id)
      !!@acknowledged[batch_id]
    end

    # Number of contracts still held in resident memory.
    def resident_record_count
      @entries.count { |_key, entry| entry[:confirmed] }
    end

    # Keys of the contracts held in resident memory. Acknowledged keys are absent
    # here even though their values remain verifiable via the on-disk store.
    def resident_keys
      @entries.select { |_key, entry| entry[:confirmed] }.keys
    end

    # Number of acknowledged contract keys; only their version markers are resident.
    def evicted_key_count
      @version_floor.size
    end

    # Vertical totals over the confirmed records still resident in memory.
    # Acknowledged contracts are totaled by re-reading the finished long-table CSV
    # via totals_from_artifact, so released values never re-accumulate here.
    def totals
      each_active_confirmed.each_with_object(Hash.new(0)) do |record, acc|
        acc[[record.contract, record.period, record.unit].join('|')] += numeric(record)
      end
    end

    # Independent verification: re-read the finished long-table CSV with SmarterCSV
    # and recompute the vertical totals from the artifact rather than from memory.
    def totals_from_artifact(path)
      rows = SmarterCSV.process(path, { verbose: :quiet, convert_values_to_numeric: true })
      rows.each_with_object(Hash.new(0)) do |row, acc|
        next if row[:state] == 'blank' || row[:state] == 'missing'

        acc[[row[:contract], row[:period], row[:unit]].join('|')] += row[:value].to_i
      end
    end

    def each_active_confirmed
      return enum_for(:each_active_confirmed) unless block_given?

      @entries.each_value { |entry| yield entry[:confirmed] if entry[:confirmed] }
    end

    # Full version history. Resident entries are served from memory; acknowledged
    # keys are re-read from the on-disk store on demand without caching.
    def history(supplier:, contract:, period:, unit:)
      key = [supplier, contract, period, unit]
      return @entries.fetch(key)[:records].map(&:to_h) if @entries.key?(key)

      evicted = read_evicted_entry(key)
      evicted ? evicted['records'] : []
    end

    # The authoritative confirmed record. Resident keys come from memory; an
    # acknowledged key forces a real re-read of the JSON store.
    def find_record(supplier:, contract:, period:, unit:)
      key = [supplier, contract, period, unit]
      return @entries.dig(key, :confirmed)&.to_h if @entries.key?(key)

      read_evicted_entry(key)&.dig('confirmed')
    end

    private

    def init_from_disk!(store_path)
      @store_path = store_path
      @entries = {}
      @version_floor = {}
      @reactivated_keys = []
      @conflicts = []
      @acknowledged = {}
      @batch_index = {}
      load_store!
    end

    def load_store!
      return unless File.file?(@store_path)

      data = JSON.parse(File.read(@store_path))
      @entries = data.fetch('entries', {}).each_with_object({}) do |(store_key, entry), acc|
        acc[decode_key(store_key)] = {
          confirmed: entry['confirmed'] ? Record.from_h(entry['confirmed']) : nil,
          records: entry['records'].map { |hash| Record.from_h(hash) },
        }
      end
      @version_floor = data.fetch('version_floor', {}).each_with_object({}) do |(store_key, marker), acc|
        acc[decode_key(store_key)] = marker
      end
      # Intentionally not hydrating 'evicted' — acknowledged contract values stay on disk.
      @conflicts = data.fetch('conflicts', [])
      @acknowledged = data.fetch('acknowledged', {})
      @batch_index = data.fetch('batch_index', {})
    end

    def persist!(newly_evicted = {})
      raw = File.file?(@store_path) ? JSON.parse(File.read(@store_path)) : {}
      evicted = raw.fetch('evicted', {})
      evicted.merge!(newly_evicted)
      # A key that received a newer correction re-entered resident memory; its stale
      # evicted copy must not be exported a second time by the long table.
      @reactivated_keys.each { |store_key| evicted.delete(store_key) }
      data = {
        'entries' => serialize_entries(@entries),
        'evicted' => evicted,
        'version_floor' => @version_floor.each_with_object({}) { |(key, marker), acc| acc[encode_key(key)] = marker },
        'conflicts' => @conflicts,
        'acknowledged' => @acknowledged,
        'batch_index' => @batch_index,
      }
      File.write(@store_path, JSON.pretty_generate(data))
    end

    def serialize_entries(collection)
      collection.transform_values do |entry|
        {
          'confirmed' => entry[:confirmed]&.to_h,
          'records' => entry[:records].map(&:to_h),
        }
      end.transform_keys { |key| encode_key(key) }
    end

    def encode_key(key)
      key.join(KEY_SEP)
    end

    def decode_key(store_key)
      store_key.split(KEY_SEP)
    end

    # Real on-demand read of one acknowledged entry. Returns nil for unknown keys
    # and never stores the result in an instance variable.
    def read_evicted_entry(key)
      return nil unless File.file?(@store_path)

      raw = JSON.parse(File.read(@store_path))
      raw.dig('evicted', encode_key(key))
    end

    # Appends an auditable record (late old version, blank/missing arrival) to an
    # acknowledged key's on-disk history. The value is not held resident.
    def append_to_evicted!(key, record_hash)
      raw = File.file?(@store_path) ? JSON.parse(File.read(@store_path)) : {}
      entry = raw.fetch('evicted', {})[encode_key(key)]
      return false unless entry

      entry['records'] << record_hash
      File.write(@store_path, JSON.pretty_generate(raw))
      true
    end

    # Streams confirmed records of acknowledged keys straight from disk.
    def each_evicted_confirmed
      return enum_for(:each_evicted_confirmed) unless block_given?
      return unless File.file?(@store_path)

      evicted = JSON.parse(File.read(@store_path)).fetch('evicted', {})
      evicted.each_value { |entry| yield entry['confirmed'] if entry['confirmed'] }
    end

    def extract_keys(row, manifest)
      manifest.key_columns.each_with_object({}) do |col, acc|
        acc[col[:key_field].to_sym] = row[:"column_#{col[:position]}"].to_s
      end
    end

    def cell_state(row, col, manifest_width)
      header = :"column_#{col[:position]}"
      # SmarterCSV pads a short row's missing trailing cells with nil, while an
      # explicitly empty cell arrives as "" — that is the missing-vs-blank boundary.
      return 'missing' if col[:position] > manifest_width || !row.key?(header) || row[header].nil?

      raw = row[header]
      return 'blank' if raw.to_s.strip.empty?
      return 'zero' if raw.to_s.strip.match?(/\A[+-]?0+(?:\.0+)?\z/)

      'value'
    end

    def register_cell(keys, col, state, csv_path, row, manifest, batch_seen, report)
      header = :"column_#{col[:position]}"
      raw_present = row.key?(header)
      record = Record.new(
        supplier: keys[:supplier], contract: keys[:contract],
        period: col[:period], unit: col[:unit],
        raw_value: raw_present ? row[header].to_s : nil,
        value: numeric_value(row[header], state), state: state,
        status: 'confirmed', batch_id: manifest.batch_id,
        seq: report[:rows], issued_at: manifest.issued_at,
        source: { 'file' => File.basename(csv_path), 'csv_line' => row[:csv_line_number], 'position' => col[:position] },
        replaces: nil,
      )
      key = record.key

      if %w[blank missing].include?(state)
        record.status = 'blank_received'
        if @entries.key?(key)
          @entries[key][:records] << record
        elsif @version_floor.key?(key)
          # Acknowledged key: append the blank/missing arrival to the on-disk trail;
          # it never overrides the confirmed value.
          append_to_evicted!(key, record.to_h)
        else
          # No value ever confirmed for this key — keep a resident placeholder so the
          # blank/missing arrival is still auditable and later values can supersede it.
          @entries[key] = { confirmed: nil, records: [record] }
        end
        return
      end

      marker = @version_floor[key]
      if marker && !@entries.key?(key)
        # Acknowledged key. A newer signed version re-enters the resident index as a
        # correction; an older one is appended to the on-disk audit trail.
        if record.newer_than?(marker['version'])
          prior = read_evicted_entry(key)
          prior_records = prior ? prior['records'].map { |hash| Record.from_h(hash) } : []
          prior_records.each { |candidate| candidate.status = 'superseded' if candidate.status == 'archived' || candidate.status == 'confirmed' }
          record.status = 'confirmed'
          record.replaces = marker['batch_id']
          @entries[key] = { confirmed: record, records: prior_records + [record] }
          @version_floor.delete(key)
          @reactivated_keys << encode_key(key)
          report[:superseded] += 1
          report[:registered] += 1
        else
          record.status = 'late_duplicate'
          append_to_evicted!(key, record.to_h)
          report[:late_duplicates] += 1
        end
        return
      end

      entry = @entries[key] ||= { confirmed: nil, records: [] }

      if (same_batch = batch_seen[key]) &&
         %w[value zero].include?(state) &&
         same_batch.raw_value != record.raw_value
        register_conflict(entry, record, same_batch)
        report[:conflicts] += 1
        return
      end
      batch_seen[key] = record if %w[value zero].include?(state)

      current = entry[:confirmed]
      if current.nil?
        entry[:confirmed] = record
        entry[:records] << record
        report[:confirmed_new] += 1
        report[:registered] += 1
      elsif record.batch_id == current.batch_id && record.raw_value != current.raw_value
        # Same signed version redelivered with a different value: dispute it and keep
        # the already-confirmed old value; both sources stay on record.
        register_conflict(entry, record, current)
        report[:conflicts] += 1
      elsif record.newer_than?(current.version)
        current.status = 'superseded'
        record.status = 'confirmed'
        record.replaces = current.batch_id
        entry[:confirmed] = record
        entry[:records] << record
        report[:superseded] += 1
        report[:registered] += 1
      else
        record.status = 'late_duplicate'
        entry[:records] << record
        report[:late_duplicates] += 1
      end
    end

    def register_conflict(entry, incoming, existing)
      incoming.status = 'conflicted'
      entry[:records] << incoming
      @conflicts << {
        'key' => incoming.key,
        'message' => "same signed version #{incoming.batch_id} delivered different values",
        'incoming' => incoming.to_h.slice('batch_id', 'raw_value', 'source'),
        'existing' => existing.to_h.slice('batch_id', 'raw_value', 'source'),
        'kept_confirmed' => entry[:confirmed]&.to_h&.slice('batch_id', 'raw_value', 'source'),
      }
    end

    def numeric_value(raw, state)
      return nil if %w[blank missing].include?(state) || raw.nil?

      text = raw.to_s.strip
      Integer(text, exception: false) || text.to_i
    end

    def numeric(record)
      record.value.is_a?(Numeric) ? record.value : record.value.to_i
    end

    def read_positional_rows(csv_path, manifest)
      headers = (1..manifest.width).map { |idx| :"column_#{idx}" }
      field_widths = logical_field_widths(csv_path)
      SmarterCSV.process(csv_path, READ_OPTIONS.merge(user_provided_headers: headers, verbose: :quiet)).map do |row|
        line = row.delete(:csv_line_number)
        next if line == 1 # printed header row is rebuilt from the signed manifest

        actual_width = field_widths.fetch(line, row.size)
        cells = headers.each_with_object({}) do |header, acc|
          position = header.to_s.delete_prefix('column_').to_i
          acc[position] = { raw: row[header], present: position <= actual_width }
        end
        {
          csv_line: line,
          width: actual_width,
          cells: cells,
          keys: manifest.key_columns.each_with_object({}) { |col, acc| acc[col[:key_field].to_sym] = cells.dig(col[:position], :raw).to_s },
        }
      end.compact
    end

    # Counts the physical fields of every logical line, honoring quoted fields that
    # span multiple physical lines. SmarterCSV pads short rows to the header width
    # with nil, which erases the original field count needed to reproduce a missing
    # trailing column on the receipt; values themselves still come from SmarterCSV.
    def logical_field_widths(csv_path)
      widths = {}
      logical_line = 0
      in_quotes = false
      field_count = 1
      saw_content = false
      File.foreach(csv_path) do |physical|
        physical.each_char do |char|
          saw_content = true
          case char
          when '"'
            in_quotes = !in_quotes
          when ','
            field_count += 1 unless in_quotes
          when "\n"
            next if in_quotes

            logical_line += 1
            widths[logical_line] = field_count
            field_count = 1
            saw_content = false
          end
        end
      end
      if saw_content
        logical_line += 1
        widths[logical_line] = field_count
      end
      widths
    end

    def receipt_cell_state(cell, manifest_width, position)
      return 'missing' if position > manifest_width || cell[:present] == false || cell[:raw].nil?
      return 'blank' if cell[:raw].to_s.strip.empty?
      return 'zero' if cell[:raw].to_s.strip.match?(/\A[+-]?0+(?:\.0+)?\z/)

      'value'
    end

    def find_active_entry(keys, col)
      key = [keys[:supplier], keys[:contract], col[:period], col[:unit]]
      @entries.dig(key, :confirmed)&.to_h
    end

    def long_table_headers
      %i[supplier contract period unit value state raw_value batch_id source_file source_csv_line source_position status]
    end

    def long_row(record)
      {
        supplier: record.supplier, contract: record.contract, period: record.period, unit: record.unit,
        value: record.value, state: record.state, raw_value: record.raw_value,
        batch_id: record.batch_id, source_file: record.source['file'],
        source_csv_line: record.source['csv_line'], source_position: record.source['position'],
        status: record.status,
      }
    end

    def csv_quote(field)
      text = field.to_s
      return text unless text.include?(',') || text.include?("\n") || text.include?('"')

      "\"#{text.gsub('"', '""')}\""
    end

    # Compares chunked delivery behavior across chunk sizes for the same batch.
    # Every run uses a fresh ledger so start/chunk/correction counters stay independent.
    class ChunkBenchmark
      def self.compare(csv_path, manifest_path, chunk_sizes:, ledger_factory:)
        chunk_sizes.map do |chunk_size|
          events = { start: 0, chunks: 0, rows_in_chunks: 0 }
          ledger = ledger_factory.call
          report = ledger.apply_batch(
            csv_path, manifest_path, chunk_size: chunk_size,
            on_start: ->(_meta) { events[:start] += 1 },
            on_chunk: ->(meta) { events[:chunks] += 1; events[:rows_in_chunks] += meta[:rows_in_chunk] },
          )
          {
            chunk_size: chunk_size,
            on_start: events[:start],
            chunks_emitted: events[:chunks],
            rows_delivered: events[:rows_in_chunks],
            registered: report[:registered],
            corrections: report[:superseded] + report[:conflicts],
            conflicts: report[:conflicts],
          }
        end
      end
    end
  end
end
