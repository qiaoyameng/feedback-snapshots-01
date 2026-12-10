# frozen_string_literal: true

require "date"

class CSV
  module ShiftLedger
    # Date/time helpers for wall-clock values, fixed UTC offsets and canonical
    # UTC strings.
    #
    # A wall clock is represented as a naive +Time+ in UTC (no real zone). The
    # fixed offset is supplied separately: from the source record, or from the
    # plant timezone table. Parsing also records the precision that arrived
    # ("01:30" vs "01:30:00" vs "01:30:00.125") so output never invents digits.
    module TimeUtil
      SECONDS_PER_DAY = 86_400

      DATE_PATTERN = %r{\d{4}[/-]\d{1,2}[/-]\d{1,2}}
      TIME_PATTERN = /\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?/
      OFFSET_PATTERN = %r{(?:Z|UTC(?:[+-]\d{2}:?\d{2})?|[+-]\d{2}:?\d{2})\z}

      Wall = Struct.new(:time, :date_text, :time_text, :seconds_text,
                        :fraction_digits, :offset_seconds, :offset_text,
                        :raw_text, keyword_init: true) do
        def date_only?
          time.nil?
        end

        def local_text
          return nil if date_only?

          time_text.to_s.tr(",", ".")
        end
      end

      module_function

      def parse_date(text)
        value = text.to_s.strip
        match = value.match(/\A(#{DATE_PATTERN})\z/)
        raise ArgumentError, "invalid date: #{text.inspect}" unless match

        year, month, day = match[1].split(%r{[/-]}).map(&:to_i)
        Date.new(year, month, day)
      rescue Date::Error
        raise ArgumentError, "invalid date: #{text.inspect}"
      end

      def parse_wall(text, default_date: nil)
        wall = wall_details(text, default_date: default_date)
        raise ArgumentError, "invalid wall clock value: #{text.inspect}" if wall.date_only?

        wall.time
      end

      def parse_boundary(text)
        value = text.to_s.strip
        return value.to_i if value.match?(/\A\d+\z/)

        if value.match?(/\A#{TIME_PATTERN}\z/)
          parse_time_fragment(value)
        else
          parse_wall(value)
        end
      end

      # Parse a legacy or new-source clock. An offset suffix is split off and
      # returned separately; it is never silently applied to the wall clock.
      # A missing date is also accepted when the registration field is only a
      # date: it will be classified as date-only evidence.
      def parse_registered_at(text, default_date: nil)
        value = text.to_s.strip
        if value.empty?
          raise ArgumentError, "empty registration time"
        end

        if value.match?(%r{\A\d{4}[/-]\d{1,2}[/-]\d{1,2}\z})
          return wall_details(value, default_date: default_date)
        end

        offset_text = nil
        offset_seconds = nil
        if (match = value.match(/\A(.+?)\s*(#{OFFSET_PATTERN})\z/))
          body = match[1].strip
          offset_text = match[2]
          offset_seconds = parse_offset(offset_text)
          if body.match?(/\A#{TIME_PATTERN}\z/) && default_date.nil?
            raise ArgumentError, "registration clock without a date: #{text.inspect}"
          end
          value = body
        end

        wall = wall_details(value, default_date: default_date)
        wall.raw_text = text.to_s.strip
        wall.offset_text = offset_text
        wall.offset_seconds = offset_seconds
        wall
      end

      def wall_details(text, default_date: nil)
        value = text.to_s.strip
        date = nil
        time_text = nil
        seconds_text = nil
        fraction_digits = nil

        if (match = value.match(/\A(?<date>#{DATE_PATTERN})\z/))
          return Wall.new(time: nil,
                          date_text: match[:date],
                          time_text: nil,
                          seconds_text: nil,
                          fraction_digits: nil)
        end

        if (match = value.match(/\A(?<date>#{DATE_PATTERN})[T\s]+(?<time>#{TIME_PATTERN})\z/))
          date_text = match[:date]
          time_text = match[:time]
        elsif (match = value.match(/\A(?<time>#{TIME_PATTERN})\z/))
          raise ArgumentError, "wall clock needs a date: #{text.inspect}" unless default_date

          date_text = format_date(default_date)
          time_text = match[:time]
        else
          raise ArgumentError, "invalid wall clock value: #{text.inspect}"
        end

        date = parse_date(date_text)
        hour_text, minute_text, second_text = time_text.split(":")
        hour_text = hour_text.rjust(2, "0")
        time_text = [hour_text, minute_text, second_text].compact.join(":")
        seconds_text = second_text
        if second_text && second_text.include?(".")
          fraction_digits = second_text.split(".", 2)[1].length
        elsif second_text && second_text.include?(",")
          fraction_digits = second_text.split(",", 2)[1].length
        end

        seconds = parse_seconds(second_text)
        time = Time.utc(date.year, date.month, date.day,
                        hour_text.to_i, minute_text.to_i, seconds)

        Wall.new(time: time,
                 date_text: date_text,
                 time_text: time_text.sub(",", "."),
                 seconds_text: seconds_text&.tr(",", "."),
                 fraction_digits: fraction_digits,
                 raw_text: text.to_s.strip)
      rescue Date::Error, ArgumentError => error
        raise error if error.is_a?(ArgumentError) && error.message.start_with?("wall clock needs")

        raise ArgumentError, "invalid wall clock value: #{text.inspect}"
      end

      def parse_time_fragment(text)
        value = text.to_s.strip
        match = value.match(/\A#{TIME_PATTERN}\z/)
        raise ArgumentError, "invalid time: #{text.inspect}" unless match

        hour, minute, second = value.split(":")
        parse_seconds(second)
        Time.utc(2000, 1, 1, hour.to_i, minute.to_i, parse_seconds(second))
      end

      def parse_seconds(text)
        return Rational(0, 1) if text.nil? || text.empty?

        value = text.tr(",", ".")
        whole, fraction = value.split(".", 2)
        result = Rational(whole.to_i, 1)
        unless fraction.nil? || fraction.empty?
          result += Rational(fraction.to_i, 10**fraction.length)
        end
        result
      end

      def parse_offset(text)
        value = text.to_s.strip
        return 0 if value.empty? || value == "Z" || value.casecmp?("UTC")

        if (match = value.match(/\AUTC(?<sign>[+-])(?<hour>\d{1,2})(?::?(?<minute>\d{2}))?\z/))
          seconds = match[:hour].to_i * 3600 + match[:minute].to_i * 60
          return match[:sign] == "-" ? -seconds : seconds
        end

        match = value.match(/\A(?<sign>[+-])(?<hour>\d{1,2}):?(?<minute>\d{2})?\z/)
        raise ArgumentError, "invalid UTC offset: #{text.inspect}" unless match

        seconds = match[:hour].to_i * 3600 + match[:minute].to_i * 60
        match[:sign] == "-" ? -seconds : seconds
      end

      def format_offset(seconds)
        return "" if seconds.nil?

        sign = seconds.negative? ? "-" : "+"
        absolute = seconds.abs
        format("%s%02d:%02d", sign, absolute / 3600, (absolute % 3600) / 60)
      end

      def format_date(date)
        date.strftime("%Y-%m-%d")
      end

      def date_of_wall(wall)
        Date.new(wall.year, wall.month, wall.day)
      end

      def format_wall(wall, precision: nil)
        base = wall.strftime("%Y-%m-%dT%H:%M:%S")
        fraction = fraction_string(wall.subsec, precision: precision)
        fraction ? "#{base}.#{fraction}" : base
      end

      def format_time(wall, precision: nil, seconds: nil)
        base = wall.strftime("%H:%M")
        show_seconds = seconds.nil? ? (wall.sec.nonzero? || wall.subsec.nonzero?) : seconds
        if show_seconds
          base = wall.strftime("%H:%M:%S")
          fraction = fraction_string(wall.subsec, precision: precision)
          base = "#{base}.#{fraction}" if fraction
        end
        base
      end

      def seconds_since_midnight(wall)
        wall.hour * 3600 + wall.min * 60 + wall.sec + wall.subsec
      end

      def utc_wall(wall, offset_seconds)
        wall - offset_seconds
      end

      def format_utc(wall, offset_seconds = 0, precision: nil)
        utc = utc_wall(wall, offset_seconds)
        base = utc.strftime("%Y-%m-%dT%H:%M:%S")
        fraction = fraction_string(utc.subsec, precision: precision, exact: !precision.nil?)
        fraction ? "#{base}.#{fraction}Z" : "#{base}Z"
      end

      # Normalize an ISO-8601/RFC3339 timestamp to a naive UTC Time.
      def parse_utc(text)
        value = text.to_s.strip
        raise ArgumentError, "invalid UTC timestamp: #{text.inspect}" if value.empty?

        value = value.sub(/Z\z/, "+00:00")
        parsed = DateTime.parse(value).new_offset(0)
        Time.utc(parsed.year, parsed.month, parsed.day,
                 parsed.hour, parsed.minute,
                 parsed.sec + parsed.sec_fraction)
      rescue Date::Error, ArgumentError
        raise ArgumentError, "invalid UTC timestamp: #{text.inspect}"
      end

      def fraction_string(fraction, precision: nil, exact: false)
        if fraction.nil? || fraction.zero?
          return precision && exact && precision.positive? ? "0" * precision : nil
        end

        scale = 1
        scale += 1 while (fraction * 10**scale).denominator != 1
        digits = (fraction * 10**scale).to_i
        result = format("%0*.*d", scale, scale, digits)
        if precision
          result = result[0, precision].ljust(precision, "0")
          return exact ? result : result.sub(/0+\z/, "")
        end

        result = result.sub(/0+\z/, "")
        result.empty? ? nil : result
      end

      def fractional_digits(value)
        text = value.to_s.sub(/Z\z/, "")
        return 0 unless text.include?(".")

        text.split(".", 2)[1].length
      end
    end
  end
end
