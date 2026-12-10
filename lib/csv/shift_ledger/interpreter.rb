# frozen_string_literal: true

require "date"
require_relative "record"
require_relative "time_util"

class CSV
  module ShiftLedger
    # Turns a source into an immutable Record.
    #
    # Order of evidence:
    # 1. explicit UTC
    # 2. local clock + explicit original offset
    # 3. local clock resolved through the plant table
    # 4. business date only
    #
    # A new-format submission that has both a local clock and a UTC value
    # keeps both: the UTC value becomes the formal instant, and the offset is
    # stored separately.
    #
    # A supplied business date is already recognized by the plant and is
    # authoritative. It is used as given; the clock-derived date is only the
    # fallback when no date was supplied.
    class Interpreter
      def initialize(stations:)
        @stations = stations
      end

      def interpret(source)
        return date_only(source) if source.date_only?
        return explicit_utc(source) if source.reported_utc_at

        wall = source.wall_clock
        business_date = source.business_date ||
                        source.station.business_date(wall)

        if source.explicit_offset?
          explicit_offset(source, business_date)
        else
          local_clock(source, business_date, wall)
        end
      end

      private

      def build(source, business_date:, evidence:, resolution:, interpretations:,
                confirmed: nil, reason: nil)
        Record.new(station: source.station,
                   business_date: business_date,
                   source: source,
                   evidence: evidence,
                   resolution: resolution,
                   interpretations: interpretations,
                   confirmed: confirmed,
                   reason: reason)
      end

      def date_only(source)
        build(source,
              business_date: source.business_date,
              evidence: EVIDENCE_DATE_ONLY,
              resolution: RESOLUTION_DATE_ONLY,
              interpretations: [],
              reason: "no clock or offset in source")
      end

      def explicit_utc(source)
        wall = source.wall_clock || source.reported_utc_at
        offset = source.utc_offset
        offset ||= offset_between(source.reported_utc_at, source.wall_clock) if source.wall_clock
        offset ||= source.station.offset_at(source.reported_utc_at)
        interpretation = Interpretation.new(wall_clock: wall,
                                            utc_offset: offset,
                                            utc: source.reported_utc_at)
        business_date = source.business_date
        unless business_date
          local_wall = source.wall_clock ||
                       TimeUtil.utc_wall(source.reported_utc_at, offset)
          business_date = source.station.business_date(local_wall)
        end
        build(source,
              business_date: business_date,
              evidence: EVIDENCE_EXPLICIT,
              resolution: RESOLUTION_RESOLVED,
              interpretations: [interpretation],
              confirmed: interpretation)
      end

      def explicit_offset(source, business_date)
        interpretation = Interpretation.new(wall_clock: source.wall_clock,
                                            utc_offset: source.utc_offset)
        build(source,
              business_date: business_date,
              evidence: EVIDENCE_EXPLICIT,
              resolution: RESOLUTION_RESOLVED,
              interpretations: [interpretation],
              confirmed: interpretation)
      end

      def local_clock(source, business_date, wall)
        candidates = source.station.interpretations(wall)

        if candidates.empty?
          return build(source,
                       business_date: business_date,
                       evidence: EVIDENCE_LOCAL,
                       resolution: RESOLUTION_GAP,
                       interpretations: [],
                       reason: "#{TimeUtil.format_time(wall, seconds: true)} does " \
                               "not exist at #{source.station.code}")
        end

        if candidates.length == 1
          return build(source,
                       business_date: business_date,
                       evidence: EVIDENCE_LOCAL,
                       resolution: RESOLUTION_RESOLVED,
                       interpretations: candidates,
                       confirmed: candidates.first)
        end

        build(source,
              business_date: business_date,
              evidence: EVIDENCE_LOCAL,
              resolution: RESOLUTION_CANDIDATE,
              interpretations: candidates,
              reason: "#{TimeUtil.format_time(wall, seconds: true)} occurs twice " \
                      "at #{source.station.code}; candidates kept")
      end

      def offset_between(utc, wall)
        ((utc.to_r - wall.to_r) * TimeUtil::SECONDS_PER_DAY).round
      end
    end
  end
end
