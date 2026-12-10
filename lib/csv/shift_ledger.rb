# frozen_string_literal: true

require "json"
require_relative "shift_ledger/time_util"
require_relative "shift_ledger/timezone_table"
require_relative "shift_ledger/station"
require_relative "shift_ledger/source_record"
require_relative "shift_ledger/record"
require_relative "shift_ledger/interpreter"
require_relative "shift_ledger/correction"
require_relative "shift_ledger/ledger"
require_relative "shift_ledger/writer"

class CSV
  # Transitional shift ledger.
  #
  # Business dates use the plant's 02:00 local boundary. A record preserves:
  #
  # * business_date
  # * utc_reported_at (the chosen, formal UTC; blank while unresolved)
  # * utc_offset (the original offset used)
  # * candidate_utc_at / candidate_utc_offsets (the full feasibility set)
  # * evidence (explicit-offset / local-clock / business-date-only / confirmed)
  #
  # Legacy fields (registered clock, shift label, batch, record id) stay for
  # audit. Corrections append versions and publish only the addressed rows.
  #
  #   registry = CSV::ShiftLedger.registry(
  #     "north" => {
  #       "boundary" => "02:00",
  #       "timezone_table" => {
  #         "2026-01-01" => "-05:00",
  #         "2026-03-08" => "-04:00",
  #         "2026-11-01" => "-05:00",
  #       },
  #     },
  #   )
  #   ledger = registry.ledger("north")
  #   ledger.add([{record_id: "A-1", registered_at: "2026-11-01 01:30"}])
  module ShiftLedger
    EVIDENCE_EXPLICIT = "explicit-offset"
    EVIDENCE_LOCAL = "local-clock"
    EVIDENCE_DATE_ONLY = "business-date-only"
    EVIDENCE_CONFIRMED = "confirmed-candidate"

    RESOLUTION_RESOLVED = "resolved"
    RESOLUTION_CANDIDATE = "candidate"
    RESOLUTION_GAP = "nonexistent-local-time"
    RESOLUTION_DATE_ONLY = "date-only"

    COLUMNS = [
      "station",
      "station_name",
      "business_date",
      "legacy_record_id",
      "legacy_batch",
      "legacy_registered_at",
      "legacy_shift",
      "shift_start",
      "shift_end",
      "local_time",
      "utc_offset",
      "utc_reported_at",
      "utc_start",
      "utc_end",
      "candidate_utc_at",
      "candidate_utc_offsets",
      "evidence",
      "confidence",
      "resolution",
      "remark",
    ].freeze

    HISTORY_COLUMNS = (COLUMNS + [
      "version",
      "revision_id",
      "received_at",
    ]).freeze

    LEGACY_ALIASES = {
      record_id: %w[record_id id 编号],
      registered_at: %w[registered_at 登记时刻],
      local_time: %w[local_time 本地时刻 本地时钟],
      business_date: %w[business_date 业务日],
      utc_offset: %w[utc_offset offset 偏移],
      utc_reported_at: %w[utc_reported_at utc UTC],
      batch: %w[batch 批次],
      legacy_shift: %w[shift 班次],
      remark: %w[remark 备注],
    }.freeze

    class PlantRegistry
      def initialize(stations)
        @stations = {}
        stations.each do |code, config|
          config = config.to_h
          @stations[code.to_s] = Station.new(
            code: code.to_s,
            name: config["name"],
            boundary: config["boundary"] || Station::DEFAULT_BOUNDARY,
            timezone_table: config["timezone_table"],
            metadata: config["metadata"] || {},
          )
        end
      end

      attr_reader :stations

      def station(code)
        @stations.fetch(code.to_s) do
          raise ArgumentError, "unknown station: #{code.inspect}"
        end
      end

      def ledger(code)
        Ledger.new(stations: [station(code)])
      end

      def ledger_set(codes = nil)
        codes ||= @stations.keys
        LedgerSet.new(stations: codes.map { |code| station(code) })
      end

      def to_h
        @stations.to_h { |code, station| [code, station.to_h] }
      end

      def self.from_json(path)
        payload = JSON.parse(File.read(path))
        new(payload)
      end

      def self.from_hash(payload)
        new(payload)
      end
    end

    module_function

    def registry(stations)
      PlantRegistry.new(stations)
    end

    def station(**attributes)
      Station.new(**attributes)
    end

    def source_record(**attributes)
      SourceRecord.new(attributes)
    end

    def correction(**attributes)
      Correction.new(attributes)
    end

    # Parse a JSON station config, e.g. examples/shift-ledger/stations.json.
    def registry_from_json(path)
      PlantRegistry.from_json(path)
    end

    # Build a station from a JSON-like date table and shift boundary.
    def station_from_table(code, table, boundary: Station::DEFAULT_BOUNDARY,
                           name: nil)
      station(code: code, name: name, boundary: boundary, timezone_table: table)
    end

    # Read a legacy column layout and map it to SourceRecords. Blank fields
    # are dropped so they do not count as evidence.
    def read_legacy(path, station:, header_aliases: LEGACY_ALIASES)
      CSV.read(path, headers: true).map do |row|
        SourceRecord.new(legacy_attributes(row, station, header_aliases))
      end
    end

    # Read a CSV that names its station on each row. Used when a weekly file
    # carries more than one plant.
    def read_multi(path, stations:, header_aliases: LEGACY_ALIASES)
      CSV.read(path, headers: true).map do |row|
        code = row["station"] or raise ArgumentError, "row is missing station"
        SourceRecord.new(legacy_attributes(row, stations.station(code),
                                           header_aliases))
      end
    end

    def legacy_attributes(row, station, header_aliases)
      attributes = {station: station}
      header_aliases.each do |target, aliases|
        source = aliases.find { |name| row.headers.include?(name) }
        next unless source

        value = row[source]
        next if value.nil? || value.to_s.strip.empty?

        attributes[target] = value
      end
      attributes
    end

    def read_corrections(path, stations:)
      CSV.read(path, headers: true).map do |row|
        station_code = row["station"] or
          raise ArgumentError, "correction is missing a station"
        attributes = {
          revision_id: row["revision_id"] || row["rev.id"] || row["编号"],
          station: stations.station(station_code),
          record_id: row["record_id"] || row["legacy_record_id"],
          batch: row["batch"],
          received_at: row["received_at"],
          business_date: row["business_date"] || row["业务日"],
          old_business_date: row["old_business_date"],
          new_business_date: row["new_business_date"] || row["新业务日"],
          corrects_business_date: row["corrects_business_date"],
          utc_offset: row["utc_offset"] || row["offset"] || row["偏移"],
          confirmed_utc_at: row["confirmed_utc_at"] || row["verified_utc_at"],
          remark: row["remark"] || row["备注"],
        }
        attributes.delete_if { |_, value| value.nil? || value.to_s.strip.empty? }
        Correction.new(attributes)
      end
    end
  end
end
