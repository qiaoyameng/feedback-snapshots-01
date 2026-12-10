# frozen_string_literal: true

module HTTParty
  module Reporting
    # The minimal response shape the engine needs from a downloader.
    #
    # headers may be a Hash or anything responding to #[]/#to_hash. A 304 has
    # no body; a body present alongside a 304 is ignored by the engine.
    class FetchResponse
      attr_reader :status, :body, :headers, :url

      def initialize(status:, body: nil, headers: {}, url: nil)
        @status = status.to_i
        @body = body
        @headers = headers || {}
        @url = url
      end

      def not_modified?
        @status == 304
      end

      def success?
        (200..299).cover?(@status)
      end

      def header(name)
        return nil if @headers.nil?

        if @headers.respond_to?(:get_fields)
          values = @headers.get_fields(name)
          values && values.first
        elsif @headers.respond_to?(:to_hash)
          hash = @headers.to_hash
          key = hash.keys.find { |candidate| candidate.to_s.casecmp?(name.to_s) }
          value = key && hash[key]
          value.is_a?(Array) ? value.first : value
        elsif @headers.respond_to?(:[])
          @headers[name] || @headers[name.to_s.downcase] || @headers[name.to_s]
        end
      end

      def header_pairs
        %w[etag last-modified].each_with_object({}) do |name, pairs|
          value = header(name)
          pairs[name] = value unless value.nil? || value.to_s.strip.empty?
        end
      end

      def validators
        Reporting.normalize_validator(header_pairs)
      end

      def body_present?
        !@body.nil? && !@body.to_s.empty?
      end
    end
  end
end
