# frozen_string_literal: true

require 'smarter_csv'
require_relative 'catalog'
require_relative 'reception'
require_relative 'source'

module PackagingArchive
  # SmarterCSV-backed ingestion.
  #
  # Receptions are read in chunks and yielded to the caller, so the actual read
  # footprint stays constant no matter how many other groups have already been
  # sealed: a file ten times longer does not need ten times the resident memory.
  # Every accepted row and every quarantined bad row keeps its physical origin.
  class Ingestion
    READER_OPTIONS = {
      with_line_numbers: true,
      on_bad_row: :collect,
      convert_values_to_numeric: false,
      strings_as_keys: false,
    }.freeze

    def initialize(chunk_size: 500, acceleration: true)
      @chunk_size = chunk_size
      @acceleration = acceleration
    end

    # Streams one reception file. Yields [Reception, chunk_index] per chunk and
    # returns the quarantine report for rows SmarterCSV could not parse.
    def receive(path)
      origin = path.to_s
      quarantine = []
      chunk_index = 0

      options = READER_OPTIONS.merge(chunk_size: @chunk_size, acceleration: @acceleration)
      SmarterCSV.each_chunk(origin, options) do |rows|
        reception = Reception.new(origin)
        rows.each { |row| reception.add(build_record(row, origin)) }
        yield(reception, chunk_index) if block_given?
        chunk_index += 1
      end

      quarantine = SmarterCSV.errors[:bad_rows] || []
      Quarantine.new(origin, quarantine)
    end

    # Convenience for small files: returns the full reception and quarantine.
    def receive_all(path)
      merged = Reception.new(path.to_s)
      report = receive(path) { |reception, _| reception.records.each { |record| merged.add(record) } }
      [merged, report]
    end

    # Builds catalog editions from a CSV of packaging rows. Every packaging
    # carries the edition and physical line it was read from.
    def load_catalog(path)
      catalog = Catalog.new
      grouped = Hash.new { |hash, key| hash[key] = { effective_on: nil, packagings: [] } }

      options = READER_OPTIONS.merge(chunk_size: @chunk_size, acceleration: @acceleration)
      SmarterCSV.each_chunk(path.to_s, options) do |rows|
        rows.each do |row|
          edition_id = row[:edition].to_s
          bucket = grouped[edition_id]
          bucket[:effective_on] ||= row[:effective_on].to_s
          bucket[:packagings] << {
            site: row[:site].to_s,
            spec: row[:spec].to_s,
            packaging: Packaging.new(spec: row[:spec].to_s, unit: row[:unit].to_sym,
                                     size: row.fetch(:size, 1)),
            source: Source.new(origin: path.to_s, edition: edition_id, line: row[:csv_line_number]),
          }
        end
      end

      grouped.each do |edition_id, payload|
        catalog.register_edition(
          CatalogEdition.new(
            edition: edition_id,
            effective_on: payload[:effective_on],
            packagings: payload[:packagings]
          )
        )
      end
      catalog
    end

    private

    def build_record(row, origin)
      ReceptionRecord.new(
        record_id: row[:record_id].to_s,
        site: row[:site].to_s,
        spec: row[:spec].to_s,
        quantity: row[:quantity],
        unit: row[:unit].to_sym,
        business_date: row[:business_date].to_s,
        signed_edition: row[:signed_edition].to_s.empty? ? nil : row[:signed_edition].to_s,
        source: Source.new(origin: origin, line: row[:csv_line_number])
      )
    end
  end

  # Bad rows never silently disappear: each one is reported with the physical
  # line span SmarterCSV recorded while reading the raw file.
  class Quarantine
    attr_reader :origin, :entries

    def initialize(origin, entries)
      @origin = origin
      @entries = entries
      freeze
    end

    def empty?
      @entries.empty?
    end

    def count
      @entries.size
    end
  end
end
