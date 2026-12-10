# frozen_string_literal: true

require "date"
require_relative "time_util"

class CSV
  module ShiftLedger
    # A plant wall-clock table.
    #
    # Preferred form: the plant's "offset valid for the date" table.
    #
    #   timezone_table: {
    #     "2026-01-01" => "-05:00",  # rule in force from here
    #     "2026-03-08" => "-04:00",  # summer
    #     "2026-11-01" => "-05:00",  # winter again
    #   }
    #
    # A change happens at the shift boundary (02:00 by default):
    #
    # * spring forward: [02:00, 03:00) local never occurs
    # * fall back:      [01:00, 02:00) local occurs twice
    #
    # Explicit transition form:
    #
    #   initial_offset: "-05:00",
    #   transitions: {
    #     "2026-03-08 03:00" => "-04:00",  # first instant of new offset
    #     "2026-11-01 01:00" => "-05:00",
    #   }
    class TimezoneTable
      Rule = Struct.new(:effective_from, :utc_offset, :effective_from_utc,
                        keyword_init: true)

      attr_reader :rules, :transition_at

      def initialize(rules, transition_at: "02:00")
        if rules.is_a?(TimezoneTable)
          @rules = rules.rules
          @gaps = rules.gaps
          @overlaps = rules.overlaps
          @transition_at = rules.transition_at
          return
        end

        @transition_at = TimeUtil.parse_boundary(transition_at)
        config = normalize_config(rules)
        if config[:transitions]
          build_from_transitions(config)
        else
          build_from_dates(config)
        end
        derive_irregular_ranges
      end

      def offsets
        @rules.map(&:utc_offset).uniq
      end

      def initial_offset
        @rules.first.utc_offset
      end

      # The rule applying to a known UTC instant.
      def rule_for_utc(utc)
        @rules.reverse.find do |rule|
          rule.effective_from_utc.nil? || utc.to_r >= rule.effective_from_utc.to_r
        end || @rules.first
      end

      # The offset in force at a known UTC instant.
      def offset_at(utc)
        rule_for_utc(utc).utc_offset
      end

      # The offset for a local wall clock. Callers should pass unambiguous
      # boundaries (02:00); inside an overlap this chooses the later (standard
      # time) interpretation.
      def offset_for_local(wall)
        candidates = interpretations(wall)
        case candidates.length
        when 0 then nil
        when 1 then candidates.first.utc_offset
        else candidates.last.utc_offset
        end
      end

      def offset_for_date(date)
        noon = Time.utc(date.year, date.month, date.day, 12, 0, 0)
        offset_for_local(noon)
      end

      def gap?(wall)
        @gaps.any? { |gap| gap.cover?(wall.to_r) }
      end

      def interpretations(wall)
        return [] if gap?(wall)

        found = []
        seen = {}
        @rules.each do |rule|
          utc = TimeUtil.utc_wall(wall, rule.utc_offset)
          next unless rule.equal?(rule_for_utc(utc))
          next if seen[utc]

          seen[utc] = true
          found << Interpretation.new(wall_clock: wall,
                                      utc_offset: rule.utc_offset,
                                      utc: utc)
        end
        found.sort_by(&:utc)
      end

      def overlapping?(wall)
        interpretations(wall).length > 1
      end

      # The first real local instant at or after +wall+. A wall clock inside
      # a spring-forward gap is moved to the gap's end, which is what the
      # shift boundary must use for a real UTC interval.
      def next_existing(wall)
        return wall unless gap?(wall)

        @rules.each do |rule|
          utc = TimeUtil.utc_wall(wall, rule.utc_offset)
          return utc if rule_for_utc(utc).equal?(rule)
        end
        Time.at(@gaps.find { |gap| gap.cover?(wall.to_r) }.end).utc
      end

      protected

      attr_reader :gaps, :overlaps

      private

      def normalize_config(rules)
        rules = rules.to_h
        keys = rules.keys.map(&:to_s)
        if (keys & %w[offsets dates transitions initial_offset default_offset]).any?
          transitions = rules["transitions"]
          table = rules["offsets"] || rules["dates"]
          {
            initial_offset: rules["initial_offset"] || rules["default_offset"],
            transitions: transitions,
            offsets: table,
          }
        else
          {initial_offset: nil, transitions: nil, offsets: rules}
        end
      end

      def build_from_dates(config)
        entries = normalize_offsets(config[:offsets])
        raise ArgumentError, "timezone table needs at least one date" if entries.empty?

        entries.sort_by!(&:first)
        initial = config[:initial_offset] || entries.first[1]
        @rules = [Rule.new(effective_from: nil,
                           utc_offset: parse_offset(initial),
                           effective_from_utc: nil)]

        entries.each_cons(2) do |(previous_date, previous_offset), (date, offset)|
          previous_seconds = parse_offset(previous_offset)
          seconds = parse_offset(offset)
          next if seconds == previous_seconds

          boundary = TimeUtil.utc_wall(
            Time.utc(date.year, date.month, date.day,
                     transition_at.hour, transition_at.min, transition_at.sec),
            previous_seconds,
          )
          @rules << Rule.new(effective_from: boundary + seconds,
                             utc_offset: seconds,
                             effective_from_utc: boundary)
        end
        sort_rules!
      end

      def build_from_transitions(config)
        @rules = []
        if config[:initial_offset]
          @rules << Rule.new(effective_from: nil,
                             utc_offset: parse_offset(config[:initial_offset]),
                             effective_from_utc: nil)
        end
        transitions = config[:transitions] || config[:offsets]
        transitions.to_h.each do |from, offset|
          wall = TimeUtil.parse_wall(from)
          seconds = parse_offset(offset)
          @rules << Rule.new(effective_from: wall,
                             utc_offset: seconds,
                             effective_from_utc: TimeUtil.utc_wall(wall, seconds))
        end
        sort_rules!
        raise ArgumentError, "timezone table needs at least one rule" if @rules.empty?
        @rules.first.effective_from_utc = nil
      end

      def sort_rules!
        @rules.sort_by! { |rule| rule.effective_from_utc || Time.utc(1900) }
      end

      def normalize_offsets(offsets)
        offsets.to_h.map do |key, offset|
          date = key.is_a?(Date) ? key : TimeUtil.parse_date(key)
          [date, offset]
        end
      end

      def parse_offset(value)
        value.is_a?(String) ? TimeUtil.parse_offset(value) : value.to_i
      end

      def derive_irregular_ranges
        @gaps = []
        @overlaps = []
        @rules.each_cons(2) do |previous, current|
          next if previous.utc_offset == current.utc_offset

          boundary = current.effective_from_utc
          earlier_local = boundary + previous.utc_offset
          later_local = boundary + current.utc_offset
          if current.utc_offset < previous.utc_offset
            @overlaps << (later_local.to_r...earlier_local.to_r)
          else
            @gaps << (earlier_local.to_r...later_local.to_r)
          end
        end
      end
    end

    # A wall-clock reading resolved with a fixed UTC offset.
    class Interpretation
      attr_reader :wall_clock, :utc_offset, :utc

      def initialize(wall_clock:, utc_offset:, utc: nil)
        @wall_clock = wall_clock
        @utc_offset = utc_offset
        @utc = utc || TimeUtil.utc_wall(wall_clock, utc_offset)
      end

      def utc_string(precision: nil)
        TimeUtil.format_utc(@utc, precision: precision)
      end

      def offset_string
        TimeUtil.format_offset(@utc_offset)
      end
    end
  end
end
