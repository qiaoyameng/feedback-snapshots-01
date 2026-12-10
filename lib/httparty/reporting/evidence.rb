# frozen_string_literal: true

require 'csv'
require 'digest'
require 'time'

module HTTParty
  module Reporting
    # A body (or just a validator) that has been observed for one region.
    #
    # The body is the canonical CSV for the region. A marker-only evidence has
    # a validator but no body: a later 304 can prove the marker is unchanged,
    # but it cannot turn the marker into deliverable rows.
    class Evidence
      attr_reader :region, :release, :url, :body, :validator, :source_digest,
                  :row_count, :fetched_at, :metadata

      def initialize(region:, release:, url:, body: nil, validator: {}, source_digest: nil,
                     row_count: nil, fetched_at: nil, metadata: {})
        @region = region.to_s
        @release = release.nil? ? nil : release.to_s
        @url = url.to_s
        @body = body
        @validator = Reporting.normalize_validator(validator)
        @source_digest = source_digest
        @row_count = row_count || default_row_count
        @fetched_at = fetched_at || Time.now.utc
        @metadata = metadata || {}
      end

      def marker_only?
        @body.nil?
      end

      def complete?
        !marker_only?
      end

      def empty?
        complete? && row_count.zero?
      end

      def state
        return :marker_only if marker_only?

        row_count.zero? ? :empty : :details
      end

      def body_digest
        @body && Digest::SHA256.hexdigest(@body)
      end

      def digest
        body_digest || @source_digest
      end

      def matches_validator?(other)
        !@validator.empty? && @validator == Reporting.normalize_validator(other)
      end

      def same_release?(release)
        return true if @release.nil? && release.nil?

        !@release.nil? && !release.nil? && @release == release.to_s
      end

      def identity
        {
          region: @region,
          release: @release,
          url: @url,
          digest: digest,
          body_digest: body_digest,
          source_digest: @source_digest,
          validator: @validator.dup,
          row_count: @row_count,
          state: state,
          marker_only: marker_only?,
          fetched_at: @fetched_at.respond_to?(:iso8601) ? @fetched_at.iso8601 : @fetched_at.to_s
        }
      end

      def to_h(include_body: false)
        result = identity.merge(metadata: @metadata.dup)
        result[:body] = @body if include_body
        result
      end

      private

      def default_row_count
        return 0 if @body.nil?

        require 'csv'
        CSV.parse(@body, headers: true).length
      rescue CSV::MalformedCSVError, ArgumentError
        0
      end
    end
  end
end
