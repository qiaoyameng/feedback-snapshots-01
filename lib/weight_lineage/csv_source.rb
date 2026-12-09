# frozen_string_literal: true

require 'digest'
require 'fileutils'
require 'smarter_csv'

module WeightLineage
  class ReadLedger
    attr_reader :label, :smarter_csv_reads, :cache_hits, :credential_files, :notes

    def initialize(label)
      @label = label
      @smarter_csv_reads = []
      @cache_hits = []
      @credential_files = []
      @notes = []
    end

    def record_smarter_csv_read(source_entry, digest, row_count, headers)
      @smarter_csv_reads << {
        engine: 'SmarterCSV::Reader',
        smarter_csv_version: SmarterCSV::VERSION,
        source_id: source_entry.id,
        path: source_entry.path,
        sha256: digest,
        row_count: row_count,
        header_count: headers.size,
        read_at: Time.now.utc.iso8601
      }
    end

    def record_cache_hit(source_entry, digest, row_count)
      @cache_hits << {
        source_id: source_entry.id,
        path: source_entry.path,
        sha256: digest,
        row_count: row_count,
        basis: 'sha256 内容寻址解析缓存，未再次调用 SmarterCSV'
      }
    end

    def record_credential_file(relative_path, digest)
      @credential_files << { path: relative_path, sha256: digest }
    end

    def note(message)
      @notes << message
    end

    def smarter_csv_read_count
      @smarter_csv_reads.size
    end

    def to_h
      {
        label: label,
        smarter_csv_read_count: smarter_csv_read_count,
        cache_hit_count: @cache_hits.size,
        smarter_csv_reads: @smarter_csv_reads,
        cache_hits: @cache_hits,
        credential_files: @credential_files,
        notes: @notes
      }
    end
  end

  class ParsedSource
    attr_reader :entry, :digest, :headers, :raw_header, :rows, :from_cache

    def initialize(entry, digest, headers, raw_header, rows, from_cache)
      @entry = entry
      @digest = digest
      @headers = headers
      @raw_header = raw_header
      @rows = rows
      @from_cache = from_cache
    end

    def row_with_line_numbers
      rows.each_with_index.map do |row, index|
        [row, index + 2]
      end
    end
  end

  class CsvRepository
    READ_OPTIONS = {
      strings_as_keys: true,
      downcase_header: false,
      convert_values_to_numeric: false,
      remove_empty_values: false,
      strip_whitespace: true,
      verbose: :quiet
    }.freeze

    attr_reader :ledger

    def initialize(task_dir, state, ledger)
      @task_dir = task_dir
      @state = state
      @ledger = ledger
    end

    def read(entry)
      absolute_path = File.join(@task_dir, entry.path)
      raise ContractError, "来件文件不存在: #{entry.path}" unless File.file?(absolute_path)

      digest = Digest::SHA256.file(absolute_path).hexdigest
      @state.remember_file(entry.path, absolute_path, digest)

      cached = @state.parsed_cache[digest]
      if cached && cached['rows'].is_a?(Array)
        @ledger.record_cache_hit(entry, digest, cached['rows'].size)
        return ParsedSource.new(
          entry, digest, cached['headers'] || [], cached['raw_header'],
          cached['rows'], true
        )
      end

      reader = SmarterCSV::Reader.new(absolute_path, READ_OPTIONS)
      rows = reader.process
      headers = effective_headers(reader, rows)
      raw_header = reader.raw_header.to_s
      row_count = rows.size

      @state.store_parsed(digest, {
        'path' => entry.path,
        'sha256' => digest,
        'headers' => headers,
        'raw_header' => raw_header,
        'rows' => rows
      })
      @ledger.record_smarter_csv_read(entry, digest, row_count, headers)

      ParsedSource.new(entry, digest, headers, raw_header, rows, false)
    end

    private

    def effective_headers(reader, rows)
      key_headers = rows.first&.keys
      return key_headers.map(&:to_s) if key_headers && !key_headers.empty?

      Array(reader.headers).map(&:to_s)
    end
  end
end
