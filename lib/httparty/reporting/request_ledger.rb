# frozen_string_literal: true

require 'digest'
require 'json'

module HTTParty
  module Reporting
    # Append-only account of conditional requests. Each entry names the URL,
    # the conditional headers actually sent, the exact evidence those headers
    # came from, the response status, the confirmation state before and after,
    # and the regions still outstanding.
    class RequestLedger
      def initialize
        @entries = []
      end

      def entries
        @entries.dup
      end

      def length
        @entries.length
      end

      def append(entry)
        frozen = entry.each_with_object({}) { |(key, value), copy| copy[key] = deep_freeze(value) }.freeze
        @entries << frozen
        frozen
      end

      def last
        @entries.last
      end

      def for_region(region)
        key = Reporting.region_key(region)
        @entries.select do |entry|
          Array(entry[:regions]).any? { |candidate| Reporting.region_key(candidate) == key }
        end
      end

      def for_url(url)
        @entries.select { |entry| entry[:url].to_s == url.to_s }
      end

      def with_status(status)
        @entries.select { |entry| entry[:status].to_i == status.to_i }
      end

      def to_a
        @entries.map { |entry| Marshal.load(Marshal.dump(entry)) }
      end

      private

      def deep_freeze(value)
        case value
        when Hash
          value.each_with_object({}) { |(key, item), copy| copy[key] = deep_freeze(item) }.freeze
        when Array
          value.map { |item| deep_freeze(item) }.freeze
        else
          value
        end
      end
    end
  end
end
