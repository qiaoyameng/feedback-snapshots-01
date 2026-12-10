# frozen_string_literal: true

module HTTParty
  module Reporting
    # Every observation is kept, so a conditional result can always be traced
    # back to the exact body or marker it relied on.
    #
    # A store is the only mutable piece of state. Copies are not required for
    # normal use; a poll appends to the same store when it is called again.
    class EvidenceStore
      def initialize(evidences = [])
        @history = Hash.new { |hash, key| hash[key] = [] }
        evidences.each { |evidence| put(evidence) }
      end

      def put(evidence)
        @history[Reporting.region_key(evidence.region)] << evidence
        evidence
      end

      def record_marker(region:, release:, url:, validator:, source_digest: nil, metadata: {})
        put(Evidence.new(
          region: region,
          release: release,
          url: url,
          validator: validator,
          source_digest: source_digest,
          row_count: 0,
          metadata: (metadata || {}).merge(marker_only: true)
        ))
      end

      def history(region)
        @history[Reporting.region_key(region)].dup
      end

      def latest(region)
        @history[Reporting.region_key(region)].last
      end

      def complete_for_release(region, release)
        history(region).reverse.find do |evidence|
          evidence.complete? && evidence.same_release?(release)
        end
      end

      def complete(region)
        history(region).reverse.find(&:complete?)
      end

      def regions
        @history.keys
      end

      def confirmed?(region, release)
        !complete_for_release(region, release).nil?
      end

      def marker_only?(region, release)
        history(region).any? do |evidence|
          evidence.marker_only? && evidence.same_release?(release)
        end
      end

      def validator(region, release = nil)
        candidates = history(region).reverse
        candidates = candidates.select { |evidence| evidence.same_release?(release) } if release
        candidates.first
      end

      def confirmation_states(catalog)
        catalog.regions.each_with_object({}) do |region, states|
          states[region.to_s] = confirmed?(region, catalog.release_for(region))
        end
      end

      def to_a
        @history.values.flatten
      end
    end
  end
end
