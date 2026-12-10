# frozen_string_literal: true

require "date"
require_relative "timezone_table"
require_relative "time_util"

class CSV
  module ShiftLedger
    # Business-day and shift boundaries for one plant.
    #
    # A business day starts at +boundary+ (02:00 by default) and runs for 24
    # local hours. Anything before the boundary belongs to the previous
    # calendar date. This is arithmetic on the local clock: during the autumn
    # collapse two 01:30 readings both map to the previous business day even
    # though their UTC instants are an hour apart.
    class Station
      DEFAULT_BOUNDARY = "02:00"

      attr_reader :code, :name, :boundary_seconds, :timezone_table, :metadata

      def initialize(code:, timezone_table:, boundary: DEFAULT_BOUNDARY,
                     name: nil, metadata: {})
        @code = code.to_s
        raise ArgumentError, "station code must not be empty" if @code.empty?

        @name = name || @code
        @boundary_seconds = parse_boundary_seconds(boundary)
        @timezone_table = TimezoneTable.new(timezone_table,
                                            transition_at: boundary)
        @metadata = metadata.dup
      end

      def station?
        true
      end

      def business_date(wall)
        date = TimeUtil.date_of_wall(wall)
        date -= 1 if TimeUtil.seconds_since_midnight(wall) < boundary_seconds
        date
      end

      def business_day_start(date)
        Time.utc(date.year, date.month, date.day,
                 boundary_seconds / 3600, (boundary_seconds % 3600) / 60,
                 boundary_seconds % 60)
      end

      def business_day_interval(date)
        start = business_day_start(date)
        start...(start + TimeUtil::SECONDS_PER_DAY)
      end

      def offset_for_business_date(date)
        timezone_table.offset_for_date(date)
      end

      def offset_at(utc)
        timezone_table.offset_at(utc)
      end

      def offset_for_local(wall)
        timezone_table.offset_for_local(wall)
      end

      def interpretations(wall)
        timezone_table.interpretations(wall)
      end

      def next_existing(wall)
        timezone_table.next_existing(wall)
      end

      def boundary_text
        format("%02d:%02d", boundary_seconds / 3600, (boundary_seconds % 3600) / 60)
      end

      def to_h
        {
          "code" => code,
          "name" => name,
          "boundary" => boundary_text,
          "timezone_table" => timezone_table.rules.map do |rule|
            {
              "effective_from_utc" => rule.effective_from_utc &&
                                      TimeUtil.format_utc(rule.effective_from_utc),
              "utc_offset" => TimeUtil.format_offset(rule.utc_offset),
            }
          end,
          "metadata" => metadata,
        }
      end

      private

      def parse_boundary_seconds(boundary)
        return boundary.to_i if boundary.is_a?(Numeric)

        text = boundary.to_s.strip
        raise ArgumentError, "invalid shift boundary: #{boundary.inspect}" unless
          text.match?(/\A\d{1,2}:\d{2}(?::\d{2})?\z/)

        hour, minute, second = text.split(":")
        hour.to_i * 3600 + minute.to_i * 60 + second.to_i
      end
    end
  end
end
