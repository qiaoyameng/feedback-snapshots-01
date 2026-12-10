# frozen_string_literal: true

module HTTParty
  module Reporting
    # Whole-group statement. It may only cite bodies that are both complete and
    # confirmed for the same release, and it never mixes generations. A single
    # region may be delivered while the group is deferred; a compliant empty
    # table from one region cannot be stitched together with another region's
    # old body.
    class Summary
      attr_reader :release, :regions, :receipts, :digest, :state, :reason, :citations

      def initialize(catalog:, receipts:, release: nil, state: :deferred, reason: nil, digest: nil)
        @catalog = catalog
        @release = release || catalog.generation
        @receipts = receipts
        @state = state
        @reason = reason
        @digest = digest
        @regions = catalog.regions
        @citations = build_citations(receipts)
      end

      def self.build(catalog, receipts, _store = nil, release: nil)
        release ||= catalog.generation

        if catalog.mixed_releases?
          return new(
            catalog: catalog,
            receipts: receipts,
            release: release,
            state: :mixed,
            reason: "catalog names more than one release: #{catalog.releases.join(', ')}"
          )
        end

        by_region = receipts.each_with_object({}) do |receipt, map|
          map[Reporting.region_key(receipt.region)] = receipt
        end

        missing = catalog.regions.reject do |region|
          receipt = by_region[Reporting.region_key(region)]
          receipt &&
            receipt.delivered? &&
            receipt.release == release &&
            !receipt.evidence.nil?
        end

        unless missing.empty?
          return new(
            catalog: catalog,
            receipts: receipts,
            release: release,
            state: :deferred,
            reason: "unconfirmed regions for #{release}: #{missing.join(', ')}"
          )
        end

        evidences = catalog.regions.map do |region|
          by_region[Reporting.region_key(region)].evidence
        end

        unless evidences.map { |evidence| evidence.release.to_s }.uniq.length == 1
          return new(
            catalog: catalog,
            receipts: receipts,
            release: release,
            state: :mixed,
            reason: 'citations span more than one release'
          )
        end

        payload = {
          release: release,
          catalog: catalog.digest,
          regions: catalog.regions.each_with_object({}) do |region, result|
            evidence = by_region[Reporting.region_key(region)].evidence
            result[region] = [evidence.release.to_s, evidence.digest]
          end
        }

        new(
          catalog: catalog,
          receipts: receipts,
          release: release,
          state: :signed,
          digest: Digest::SHA256.hexdigest(JSON.generate(payload))
        )
      end

      def signed?
        @state == :signed && !@digest.nil?
      end

      def deferred?
        @state == :deferred
      end

      def mixed?
        @state == :mixed
      end

      def all_empty?
        @receipts.all? { |receipt| receipt.delivered? && receipt.empty? }
      end

      def cites
        @citations
      end

      def to_h
        {
          release: @release,
          regions: @regions,
          state: @state,
          signed: signed?,
          deferred: deferred?,
          mixed: mixed?,
          reason: @reason,
          digest: @digest,
          citations: @citations
        }
      end

      private

      def build_citations(receipts)
        receipts.each_with_object({}) do |receipt, result|
          result[receipt.region.to_s] = receipt.evidence && receipt.evidence.identity
        end
      end
    end
  end
end
