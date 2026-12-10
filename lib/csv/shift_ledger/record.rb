# frozen_string_literal: true

require "date"
require_relative "time_util"

class CSV
  module ShiftLedger
    # An immutable normalized row.
    #
    # +interpretations+ is the candidate set at publication time. It stays
    # attached after a candidate is confirmed, so later corrections can be
    # checked against what was originally possible. +confirmed+ is the single
    # chosen interpretation, if evidence supports one.
    class Record
      attr_reader :station, :business_date, :source, :evidence, :resolution,
                  :interpretations, :confirmed, :reason

      def initialize(station:, business_date:, source:, evidence:, resolution:,
                     interpretations:, confirmed: nil, reason: nil)
        @station = station
        @business_date = business_date
        @source = source
        @evidence = evidence
        @resolution = resolution
        @interpretations = interpretations.freeze
        @confirmed = confirmed
        @reason = reason
        freeze
      end

      def record_id
        source.record_id
      end

      def batch
        source.batch
      end

      def legacy_shift
        source.legacy_shift
      end

      def date_only?
        evidence == EVIDENCE_DATE_ONLY
      end

      def ambiguous?
        resolution == RESOLUTION_CANDIDATE
      end

      def gap?
        resolution == RESOLUTION_GAP
      end

      def resolved?
        resolution == RESOLUTION_RESOLVED
      end

      def confirmed?
        !confirmed.nil?
      end

      def candidates
        interpretations
      end

      def utc_reported_at
        confirmed&.utc_string(precision: utc_fraction_digits)
      end

      def reported_utc_offset
        confirmed&.offset_string
      end

      # The source clock, preserving its own precision. Blank for date-only
      # evidence, which never invents a time.
      def local_time
        return nil if date_only?

        source.local_text
      end

      # Keep the legacy field exactly as received for a row that came straight
      # from a legacy CSV. A constructed source still renders losslessly.
      def legacy_registered_at
        wall = source.registered_at
        return nil unless wall

        legacy = source.raw[:registered_at]
        legacy = legacy.raw_text if legacy.is_a?(TimeUtil::Wall)
        return legacy.to_s if legacy

        base = TimeUtil.format_wall(wall.time)
        wall.offset_text ? "#{base}#{wall.offset_text}" : base
      end

      # Keep the wall clock's own fractional precision. Do not consult the
      # confirmed UTC value: minute-only sources legitimately stay at minute
      # precision even though the UTC conversion adds seconds.
      def utc_fraction_digits
        return nil unless confirmed

        source_fraction_digits
      end

      def source_fraction_digits
        digits = 0
        [source.registered_at, source.local_time].compact.each do |wall|
          next unless wall.seconds_text
          next unless wall.seconds_text.include?(".")

          digits = [digits, wall.seconds_text.split(".", 2)[1].length].max
        end
        digits = [digits, source.utc_fraction_digits].max
        digits
      end

      def shift_start
        return nil unless business_date

        station.business_day_start(business_date)
      end

      def shift_end
        return nil unless business_date

        shift_start + TimeUtil::SECONDS_PER_DAY
      end

      # For a date-only row the shift interval is still emitted from the
      # plant table so downstream daily aggregation can use the row.
      def utc_start
        return nil unless shift_start

        wall = utc_start_wall
        TimeUtil.format_utc(wall, station.offset_for_local(wall))
      end

      # The next boundary, not start + 24h: a spring-forward business day is
      # 23 real hours and a fall-back day is 25.
      def utc_end
        return nil unless shift_end

        wall = station.next_existing(shift_end)
        TimeUtil.format_utc(wall, station.offset_for_local(wall))
      end


      def utc_start_wall
        station.next_existing(shift_start)
      end

      def utc_interval
        return nil unless shift_start && shift_end

        [utc_start, utc_end]
      end

      def candidate_utc_at
        interpretations.map do |interpretation|
          interpretation.utc_string(precision: utc_fraction_digits)
        end.join("|")
      end

      # A UTC-only source still knows one candidate instant even without a
      # local clock. Surface it so the row is sortable by UTC.
      def sort_utc
        utc_reported_at || interpretations.first&.utc_string
      end

      def candidate_utc_offsets
        interpretations.map(&:offset_string).join("|")
      end

      def to_row
        {
          "station" => station.code,
          "station_name" => station.name,
          "business_date" => business_date && TimeUtil.format_date(business_date),
          "legacy_record_id" => legacy_id,
          "legacy_batch" => batch,
          "legacy_registered_at" => legacy_registered_at,
          "legacy_shift" => legacy_shift,
          "shift_start" => shift_start && TimeUtil.format_wall(shift_start),
          "shift_end" => shift_end && TimeUtil.format_wall(shift_end),
          "local_time" => local_time,
          "utc_offset" => reported_utc_offset,
          "utc_reported_at" => utc_reported_at,
          "utc_start" => utc_start,
          "utc_end" => utc_end,
          "candidate_utc_at" => candidate_utc_at,
          "candidate_utc_offsets" => candidate_utc_offsets,
          "evidence" => evidence,
          "confidence" => confidence,
          "resolution" => resolution,
          "remark" => remark,
        }
      end

      def confidence
        case resolution
        when RESOLUTION_RESOLVED then "high"
        when RESOLUTION_CANDIDATE then "medium"
        else "none"
        end
      end

      def remark
        note =
          case resolution
          when RESOLUTION_CANDIDATE
            "two feasible UTC instants; formal UTC left blank"
          when RESOLUTION_GAP
            "local clock skipped by DST"
          when RESOLUTION_DATE_ONLY
            "business date only; clock and offset unavailable"
          end
        [reason, note, source.remark].compact.reject(&:empty?).join("; ")
      end

      def key
        [station.code, business_date, record_id || batch || source.local_text]
      end

      def legacy_id
        record_id
      end

      def with_business_date(date, reason: nil)
        copy(business_date: date, reason: reason)
      end

      def with_confirmed(interpretation, evidence: nil, reason: nil)
        copy(evidence: evidence || EVIDENCE_CONFIRMED,
             resolution: RESOLUTION_RESOLVED,
             confirmed: interpretation,
             reason: reason)
      end

      def with_reinterpretation(interpretations, confirmed:,
                                evidence: nil, resolution: nil, reason: nil)
        copy(interpretations: interpretations,
             confirmed: confirmed,
             evidence: evidence || self.evidence,
             resolution: resolution || self.resolution,
             reason: reason)
      end

      private

      def copy(**changes)
        Record.new(station: station,
                   business_date: changes.fetch(:business_date, business_date),
                   source: source,
                   evidence: changes.fetch(:evidence, evidence),
                   resolution: changes.fetch(:resolution, resolution),
                   interpretations: changes.fetch(:interpretations, interpretations),
                   confirmed: changes.fetch(:confirmed, confirmed),
                   reason: changes.fetch(:reason, reason))
      end
    end
  end
end
