# frozen_string_literal: true

require "date"
require_relative "time_util"

class CSV
  module ShiftLedger
    # One incoming record: legacy ticket or new-format submission.
    #
    # Evidence forms:
    #
    # * explicit offset:  registered_at ends in "-04:00" / "-05:00"
    # * bare local clock: registered_at or local_time has no offset
    # * business date only: business_date given without any clock
    # * already-known UTC: utc_reported_at is supplied
    #
    # Source precision is retained verbatim: "01:30" stays minute precision;
    # "01:30:00.125" keeps its fraction.
    class SourceRecord
      attr_reader :raw, :station, :business_date, :registered_at, :local_time,
                  :utc_offset, :reported_utc_at, :record_id, :batch,
                  :legacy_shift, :remark, :utc_fraction_digits

      def initialize(attributes)
        attributes = attributes.to_h
        @raw = attributes
        @station = fetch_station(attributes)
        @record_id = presence(attributes[:record_id])
        @batch = presence(attributes[:batch])
        @legacy_shift = presence(attributes[:legacy_shift])
        @remark = presence(attributes[:remark])
        @business_date = parse_date(attributes[:business_date])
        if @business_date.nil? && attributes[:registered_at].is_a?(String) &&
           attributes[:registered_at].strip.match?(%r{\A\d{4}[/-]\d{1,2}[/-]\d{1,2}\z})
          @business_date = parse_date(attributes[:registered_at])
        end
        @registered_at = parse_registered(attributes[:registered_at])
        @local_time = parse_local(attributes[:local_time])
        @utc_fraction_digits = fraction_digits(attributes[:utc_reported_at])
        @reported_utc_at = parse_utc(attributes[:utc_reported_at])
        @utc_offset = supplied_offset(attributes)

        validate!
      end

      def wall
        return registered_at if registered_at&.time
        return local_time if local_time&.time

        nil
      end

      def wall_clock
        wall&.time
      end

      def local_text
        wall&.local_text
      end

      def explicit_offset?
        !utc_offset.nil?
      end

      def date_only?
        wall_clock.nil? && reported_utc_at.nil?
      end

      def evidence
        if reported_utc_at
          EVIDENCE_EXPLICIT
        elsif explicit_offset?
          EVIDENCE_EXPLICIT
        elsif date_only?
          EVIDENCE_DATE_ONLY
        else
          EVIDENCE_LOCAL
        end
      end

      private

      def fetch_station(attributes)
        station = attributes.fetch(:station) do
          raise ArgumentError, "a station is required"
        end
        unless station.respond_to?(:station?) && station.station?
          raise ArgumentError, "station must be a ShiftLedger::Station"
        end
        station
      end

      def presence(value)
        return nil if value.nil?

        text = value.to_s
        text.empty? ? nil : text
      end

      def parse_date(value)
        return nil if value.nil? || value.to_s.strip.empty?
        return value if value.is_a?(Date) && !value.is_a?(DateTime)

        TimeUtil.parse_date(value)
      end

      def parse_registered(value)
        return nil if value.nil? || value.to_s.strip.empty?
        return value if value.is_a?(TimeUtil::Wall)
        return wrap_wall(value, with_offset: true) if wall_object?(value)

        TimeUtil.parse_registered_at(value, default_date: business_date)
      end

      def parse_local(value)
        return nil if value.nil? || value.to_s.strip.empty?
        return value if value.is_a?(TimeUtil::Wall)
        if wall_object?(value)
          return wrap_wall(value, with_offset: false, date: business_date)
        end

        TimeUtil.wall_details(value, default_date: business_date)
      end

      def wall_object?(value)
        value.is_a?(Time) || value.is_a?(DateTime)
      end

      def wrap_wall(value, with_offset: false, date: nil)
        local = if value.is_a?(Time)
                  value.getlocal(value.utc_offset)
                else
                  value
                end
        minute = local.respond_to?(:min) ? local.min : local.minute
        fraction = local.respond_to?(:subsec) ? local.subsec : local.sec_fraction
        time = Time.utc(local.year, local.month, local.day,
                        local.hour, minute, local.sec + fraction)
        wall_date = date || TimeUtil.date_of_wall(time)
        offset_text = nil
        offset_seconds = nil
        if with_offset && !value.is_a?(DateTime)
          offset_seconds = value.utc_offset
          offset_text = TimeUtil.format_offset(offset_seconds)
        elsif with_offset && value.is_a?(DateTime)
          offset_seconds = (value.offset * 86_400).to_i
          offset_text = TimeUtil.format_offset(offset_seconds)
        end

        TimeUtil::Wall.new(time: time,
                           date_text: TimeUtil.format_date(wall_date),
                           time_text: TimeUtil.format_time(time, seconds: true),
                           offset_seconds: offset_seconds,
                           offset_text: offset_text)
      end

      def parse_utc(value)
        return nil if value.nil? || value.to_s.strip.empty?
        return value if value.is_a?(Time)

        TimeUtil.parse_utc(value)
      end

      def fraction_digits(value)
        return 0 if value.nil?

        text = value.to_s.sub(/Z\z/, "")
        text.include?(".") ? text.split(".", 2)[1].length : 0
      end

      def supplied_offset(attributes)
        value = attributes[:utc_offset]
        if value.nil? || value.to_s.strip.empty?
          return registered_at&.offset_seconds
        end

        value.is_a?(Numeric) ? value.to_i : TimeUtil.parse_offset(value)
      end

      def validate!
        unless @registered_at || @local_time || @reported_utc_at || @business_date
          raise ArgumentError, "record #{@record_id.inspect} has no time evidence"
        end
        # A registration field may contain only a date. That is date-only
        # evidence; it is valid because the date itself is the business date.
      end
    end
  end
end
