# frozen_string_literal: true

module HTTParty
  module Reporting
    # A per-region delivery statement. The receipt names the body that was
    # actually used, not merely the status that was received.
    #
    # States:
    #   :details      complete body with rows, matching the catalogued release
    #   :empty        complete compliant empty body for that release
    #   :reused       a 304 confirmed the same stored body for that release
    #   :stale        a 304 confirmed an older body, which cannot be promoted
    #   :marker_only  local evidence is a validator without a body
    #   :undeclared   a shared response declared no section for this region
    #   :missing      the response delivered neither body nor usable evidence
    class Receipt
      attr_reader :region, :release, :url, :status, :evidence, :state, :reason

      def initialize(region:, release:, url:, status:, evidence: nil, state: nil, reason: nil)
        @region = region.to_s
        @release = release.nil? ? nil : release.to_s
        @url = url.to_s
        @status = status.to_i
        @evidence = evidence
        @state = state || default_state
        @reason = reason
      end

      def delivered?
        !@evidence.nil? && @evidence.complete? && @evidence.same_release?(@release)
      end

      def empty?
        delivered? && @evidence.row_count.zero?
      end

      def details?
        delivered? && !empty?
      end

      def marker_only?
        @state == :marker_only || (@evidence && @evidence.marker_only?)
      end

      def stale?
        @state == :stale || (delivered? && false) || (!@release.nil? && !@evidence.nil? && !@evidence.same_release?(@release))
      end

      def reused?
        @state == :reused
      end

      def evidence_digest
        @evidence && @evidence.digest
      end

      def evidence_key
        return nil unless @evidence

        {
          region: @evidence.region,
          release: @evidence.release,
          digest: @evidence.digest,
          row_count: @evidence.row_count,
          state: @evidence.state
        }
      end

      def to_h
        {
          region: @region,
          release: @release,
          url: @url,
          status: @status,
          state: @state,
          delivered: delivered?,
          empty: empty?,
          details: details?,
          marker_only: marker_only?,
          stale: stale?,
          reused: reused?,
          reason: @reason,
          evidence: @evidence && @evidence.identity,
          body_digest: @evidence && @evidence.body_digest
        }
      end

      private

      def default_state
        return :missing if @evidence.nil?

        if !@evidence.complete?
          :marker_only
        elsif !@evidence.same_release?(@release)
          :stale
        elsif @evidence.empty?
          :empty
        else
          :details
        end
      end
    end
  end
end
