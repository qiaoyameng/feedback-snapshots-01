# frozen_string_literal: true

require_relative "page_result"

module Reconciliation
  module Delivery
    # One verdict for a shared delivery docket, frozen at a checkpoint.
    # Unpublished verdicts keep every page individually queryable; published
    # verdicts carry the single version chosen for the whole supplier and
    # the accounting partitions produced under it.
    class ManifestDecision
      attr_reader :decision_id, :manifest_id, :decided_at, :published,
                  :selected_version_id, :page_results, :partitions, :reason,
                  :amends_decision_id, :summary

      def initialize(decision_id:, manifest_id:, decided_at:, page_results:,
                     partitions:, selected_version_id:, reason: nil,
                     amends_decision_id: nil)
        @decision_id = decision_id.dup.freeze
        @manifest_id = manifest_id.dup.freeze
        @decided_at = decided_at
        @page_results = page_results.dup.freeze
        @partitions = partitions.dup.freeze
        @selected_version_id = selected_version_id
        @reason = reason
        @amends_decision_id = amends_decision_id
        @published = !selected_version_id.nil?
        @summary = build_summary
        freeze
      end

      def published?
        @published
      end

      def page_result(page_id)
        @page_results.find { |result| result.page_id == page_id }
      end

      def partition(page_id)
        @partitions.find { |partition| partition.page_id == page_id }
      end

      def amendment?
        !@amends_decision_id.nil?
      end

      private

      def build_summary
        {
          decision_id: @decision_id,
          manifest_id: @manifest_id,
          decided_at: @decided_at,
          published: @published,
          selected_version_id: @selected_version_id,
          reason: @reason,
          amends_decision_id: @amends_decision_id,
          pages: @partitions.map do |partition|
            {
              page_id: partition.page_id,
              partition_id: partition.partition_id,
              supplier_id: partition.supplier_id,
              version_id: partition.version_id,
              flow_count: partition.flows.size,
              coordinates: partition.flows.map { |flow| flow[:cell_coordinate] }
            }
          end
        }.freeze
      end
    end
  end
end
