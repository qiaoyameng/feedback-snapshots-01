# frozen_string_literal: true

require "date"
require_relative "timezone_table"
require_relative "time_util"

class CSV
  module ShiftLedger
    # A correction filed against an already-published record or business day.
    #
    # Scope is always station plus at least one of record_id or
    # business_date. That is what keeps two business days that happen to
    # share the same UTC instant independent.
    #
    # A paper ticket that only corrects the business date is expressed as an
    # ordinary correction: +business_date+ addresses the current row, and
    # +new_business_date+ says where it moves. Nothing else changes.
    #
    #   correction(revision_id: "r7", station: north,
    #              record_id: "A-1", business_date: "2026-11-01",
    #              new_business_date: "2026-11-02")
    class Correction
      attr_reader :revision_id, :station, :record_id, :batch, :received_at,
                  :old_business_date, :new_business_date, :utc_offset,
                  :confirmed_utc_at, :remark

      def initialize(attributes)
        attributes = attributes.to_h
        @revision_id = required(attributes, :revision_id).to_s
        @station = station!(attributes[:station])
        @record_id = presence(attributes[:record_id])
        @batch = presence(attributes[:batch])
        @received_at = parse_utc(attributes[:received_at])
        @utc_offset = parse_offset(attributes[:utc_offset])
        @confirmed_utc_at = parse_utc(attributes[:confirmed_utc_at])
        @remark = presence(attributes[:remark])

        @new_business_date = parse_date(attributes[:new_business_date])
        @corrects_business_date = truthy?(attributes[:corrects_business_date])
        @corrects_business_date ||= !@new_business_date.nil?
        @old_business_date = parse_date(attributes[:old_business_date])
        @business_date = parse_date(attributes[:business_date])

        if @corrects_business_date
          @old_business_date ||= @business_date
          if @old_business_date.nil? || @new_business_date.nil?
            raise ArgumentError,
                  "correction #{revision_id} needs current and new business dates"
          end
        end

        if @corrects_business_date.nil? && @record_id.nil? && @business_date.nil?
          raise ArgumentError,
                  "correction #{revision_id} must name a record or business date"
        end
      end

      def business_date_correction?
        @corrects_business_date
      end

      def candidate_confirmation?
        !confirmed_utc_at.nil?
      end

      def utc_correction?
        !utc_offset.nil?
      end

      # The date of the rows being addressed. A business-date correction is
      # still scoped to the day on which the original was filed.
      def target_business_date
        @old_business_date || @business_date
      end

      def matches?(record)
        return false unless record.station.code == station.code
        return false if record_id && record.record_id != record_id
        return false if batch && record.batch != batch
        return false if target_business_date && record.business_date != target_business_date

        true
      end

      private

      def truthy?(value)
        return false if value.nil?

        text = value.to_s.strip
        %w[1 true yes y t].include?(text.downcase)
      end

      def station!(station)
        unless station.respond_to?(:station?) && station.station?
          raise ArgumentError, "correction station must be a Station"
        end
        station
      end

      def required(attributes, key)
        value = presence(attributes[key])
        raise ArgumentError, "correction needs #{key}" if value.nil?

        value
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

      def parse_utc(value)
        return nil if value.nil? || value.to_s.strip.empty?
        return value if value.is_a?(Time)

        TimeUtil.parse_utc(value)
      end

      def parse_offset(value)
        return nil if value.nil? || value.to_s.strip.empty?
        return value.to_i if value.is_a?(Numeric)

        TimeUtil.parse_offset(value)
      end
    end
  end
end
