# frozen_string_literal: true

require "date"
require_relative "correction"
require_relative "interpreter"
require_relative "record"
require_relative "time_util"

class CSV
  module ShiftLedger
    # Append-only ledger with a current view and complete version history.
    #
    # +add+ publishes a revision. +revise+ appends a correction revision that
    # replaces only the addressed rows. No version is ever mutated, so a
    # daily report can still show the candidates and legacy shift as they
    # stood when the day was filed.
    class Ledger
      Version = Struct.new(:revision_id, :sequence, :received_at, :records,
                           :kind, :addressed_keys, keyword_init: true)
      Entry = Struct.new(:record, :version, keyword_init: true)

      attr_reader :stations, :versions

      def initialize(stations:)
        @stations = Array(stations)
        @interpreter = Interpreter.new(stations: @stations)
        @current = {}
        @versions = []
        @version_by_id = {}
      end

      def add(records, revision_id: nil, received_at: nil)
        entries = Array(records).map do |record|
          if record.is_a?(Record)
            record
          elsif record.is_a?(SourceRecord)
            @interpreter.interpret(record)
          elsif record.is_a?(Hash)
            attributes = record.dup
            attributes[:station] ||= @stations.first
            @interpreter.interpret(SourceRecord.new(attributes))
          else
            raise ArgumentError, "unsupported record: #{record.inspect}"
          end
        end
        entries.each do |record|
          if @current.key?(record.key)
            raise ArgumentError, "duplicate record #{record.key.inspect}"
          end
        end

        revision_id ||= format("r%04d", @versions.length + 1)
        ensure_new_revision!(revision_id)

        version = Version.new(revision_id: revision_id,
                              sequence: @versions.length + 1,
                              received_at: parse_utc(received_at),
                              records: entries.freeze,
                              kind: :add,
                              addressed_keys: entries.map(&:key).freeze)
        entries.each do |record|
          @current[record.key] = Entry.new(record: record, version: version)
        end
        @versions << version
        @version_by_id[revision_id] = version
        version
      end

      def revise(correction)
        targets = select_targets(correction)
        if targets.empty?
          raise ArgumentError,
                "correction #{correction.revision_id} matched no current row"
        end
        ensure_new_revision!(correction.revision_id)

        replacements = targets.map { |entry| apply(correction, entry.record) }
        previous_keys = targets.map { |entry| entry.record.key }
        replacement_keys = replacements.map(&:key)
        collisions = replacement_keys & (@current.keys - previous_keys)
        unless collisions.empty?
          raise ArgumentError,
                "correction #{correction.revision_id} would overwrite #{collisions.inspect}"
        end

        targets.each { |entry| @current.delete(entry.record.key) }
        version = Version.new(revision_id: correction.revision_id,
                              sequence: @versions.length + 1,
                              received_at: correction.received_at,
                              records: replacements.freeze,
                              kind: :correction,
                              addressed_keys: previous_keys.freeze)
        replacements.each do |record|
          @current[record.key] = Entry.new(record: record, version: version)
        end
        @versions << version
        @version_by_id[correction.revision_id] = version
        version
      end

      # Scoped patch: only the affected station/date rows and their UTC
      # intervals. It never republishes untouched stations or days.
      #
      # The returned manifest groups rows by station and business date. A
      # correction that touches one date at a station therefore cannot leak
      # another date, even if the two share a UTC instant.
      def patch(correction)
        version = revise(correction)
        patch_manifest(version)
      end

      # The patch is scoped by the dates the correction addressed, not by the
      # dates rows moved to. If a paper ticket merely corrects the business
      # date, that is still a change to the original station/day entry.
      # A revision holds only affected rows. An address-scoped correction
      # therefore produces a patch manifest no wider than that station/date.
      def patch_manifest(version)
        grouped = version.records.group_by { |record| record.station.code }
        grouped.map do |station_code, records|
          addressed = version.addressed_keys
                            .select { |key| key[0] == station_code }
                            .group_by { |key| key[1] }
                            .sort_by(&:first)
          {
            "station" => station_code,
            "dates" => addressed.map do |date, keys|
              day_records = records.select { |record| record.key[1] == date }
              day_records = records if day_records.empty?
              {
                "business_date" => TimeUtil.format_date(date),
                "utc_start" => day_records.first&.utc_start,
                "utc_end" => day_records.first&.utc_end,
                "record_ids" => keys.map { |key| key[2] },
                "rows" => day_records,
                "result_business_dates" => day_records.map do |record|
                  TimeUtil.format_date(record.business_date)
                end.uniq.sort,
              }
            end,
            "addressed_dates" => addressed.map { |date, _| TimeUtil.format_date(date) },
            "revision_id" => version.revision_id,
            "version" => version.sequence,
          }
        end
      end

      # The new intervals written by a correction. These are the replaced
      # rows' intervals; callers must not derive them from the source date.
      def revised_intervals(correction)
        version = revise(correction)
        version.records.map do |record|
          {
            "station" => record.station.code,
            "business_date" => TimeUtil.format_date(record.business_date),
            "utc_start" => record.utc_start,
            "utc_end" => record.utc_end,
            "record_id" => record.record_id,
          }
        end
      end

      def current
        @current.values.map(&:record).sort_by do |record|
          [record.station.code, record.business_date.to_s, record.record_id.to_s]
        end
      end

      def current_rows
        @current.values.sort_by do |entry|
          [entry.record.station.code, entry.record.business_date.to_s,
           entry.record.record_id.to_s]
        end
      end

      def history
        @versions.flat_map do |version|
          version.records.map do |record|
            HistoryRow.new(record: record, version: version)
          end
        end
      end

      def history_for(station_code, business_date, record_id = nil)
        history.select do |row|
          row.record.station.code == station_code.to_s &&
            row.record.business_date == business_date &&
            (record_id.nil? || row.record.record_id == record_id.to_s)
        end
      end

      def version(revision_id)
        @version_by_id[revision_id]
      end

      def find(station_code, business_date, record_id = nil)
        matches = current.select do |record|
          record.station.code == station_code.to_s &&
            record.business_date == business_date &&
            (record_id.nil? || record.record_id == record_id.to_s)
        end
        record_id ? matches.first : matches
      end

      def station(code)
        @stations.find { |candidate| candidate.code == code.to_s } ||
          raise(ArgumentError, "unknown station: #{code.inspect}")
      end

      private

      def ensure_new_revision!(revision_id)
        if @version_by_id.key?(revision_id.to_s)
          raise ArgumentError, "revision #{revision_id.inspect} already exists"
        end
      end

      def select_targets(correction)
        @current.values.select { |entry| correction.matches?(entry.record) }
      end

      def apply(correction, record)
        if correction.business_date_correction?
          return record.with_business_date(
            correction.new_business_date,
            reason: correction.remark || "business date corrected",
          )
        end

        if correction.candidate_confirmation?
          return confirm_candidate(correction, record)
        end

        if correction.utc_correction?
          return correct_offset(correction, record)
        end

        raise ArgumentError,
              "correction #{correction.revision_id} has nothing to apply"
      end

      def confirm_candidate(correction, record)
        candidates = record.interpretations
        if candidates.length < 2
          current = record.confirmed
          if current && same_instant?(current.utc, correction.confirmed_utc_at)
            return record.with_confirmed(current,
                                         reason: correction.remark ||
                                                 "candidate confirmed")
          end
          raise ArgumentError,
                "correction #{correction.revision_id}: no matching candidate " \
                "for #{record.record_id}"
        end

        chosen = candidates.find do |candidate|
          same_instant?(candidate.utc, correction.confirmed_utc_at)
        end
        if chosen.nil?
          raise ArgumentError,
                "correction #{correction.revision_id}: " \
                "#{TimeUtil.format_utc(correction.confirmed_utc_at)} is not a " \
                "candidate for #{record.record_id}"
        end

        record.with_confirmed(chosen,
                              reason: correction.remark || "candidate confirmed")
      end

      def correct_offset(correction, record)
        wall = record.source.wall_clock
        raise ArgumentError,
              "correction #{correction.revision_id}: row has no local clock" if wall.nil?

        interpretation = Interpretation.new(wall_clock: wall,
                                            utc_offset: correction.utc_offset)
        record.with_reinterpretation([interpretation],
                                     confirmed: interpretation,
                                     evidence: EVIDENCE_EXPLICIT,
                                     resolution: RESOLUTION_RESOLVED,
                                     reason: correction.remark || "offset corrected")
      end

      def same_instant?(left, right)
        return false if left.nil? || right.nil?

        left.to_r == right.to_r
      end

      def parse_utc(value)
        return nil if value.nil? || value.to_s.strip.empty?
        return value if value.is_a?(Time)

        TimeUtil.parse_utc(value)
      end
    end

    # Ledgers for several plants, used for a weekly run.
    #
    # Each plant keeps its own append-only ledger. A correction is routed to
    # the ledger named by its station, so it can only revise that plant.
    class LedgerSet
      attr_reader :ledgers

      def initialize(stations:)
        @ledgers = {}
        Array(stations).each do |station|
          @ledgers[station.code] = Ledger.new(stations: [station])
        end
      end

      def ledger(code)
        @ledgers.fetch(code.to_s) do
          raise ArgumentError, "unknown station: #{code.inspect}"
        end
      end

      def add(station_code, records, **options)
        ledger(station_code).add(records, **options)
      end

      def revise(correction)
        ledger(correction.station.code).revise(correction)
      end

      def patch(correction)
        ledger(correction.station.code).patch(correction)
      end

      def patch_manifest(version)
        code = version.records.first.station.code
        ledger(code).patch_manifest(version)
      end

      def current
        @ledgers.values.flat_map(&:current).sort_by do |record|
          [record.station.code, record.business_date.to_s, record.record_id.to_s]
        end
      end

      def history
        @ledgers.values.flat_map(&:history)
      end

      def find(station_code, business_date, record_id = nil)
        ledger(station_code).find(station_code, business_date, record_id)
      end

      def history_for(station_code, business_date, record_id = nil)
        ledger(station_code).history_for(station_code, business_date, record_id)
      end
    end

    # A row as published in a specific version.
    class HistoryRow
      attr_reader :record, :version

      def initialize(record:, version:)
        @record = record
        @version = version
      end

      def to_row
        record.to_row.merge(
          "version" => version.sequence.to_s,
          "revision_id" => version.revision_id,
          "received_at" => version.received_at &&
                            TimeUtil.format_utc(version.received_at),
        )
      end
    end
  end
end
