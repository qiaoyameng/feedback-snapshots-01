# frozen_string_literal: true

module Reconciliation
  module Delivery
    # The formal accounting partition of one delivery page. Once sealed it
    # cannot be replaced, and it never accepts a flow from another supplier,
    # even when that flow carries the same display-normalized heading.
    class AccountingPartition
      class SupplierMismatch < StandardError; end
      class SealedPartitionError < StandardError; end

      attr_reader :partition_id, :supplier_id, :manifest_id, :page_id,
                  :version_id, :flows, :sealed_at

      def initialize(partition_id:, supplier_id:, manifest_id:, page_id:, version_id:)
        @partition_id = partition_id.dup.freeze
        @supplier_id = supplier_id.dup.freeze
        @manifest_id = manifest_id.dup.freeze
        @page_id = page_id.dup.freeze
        @version_id = version_id.dup.freeze
        @flows = []
        @sealed_at = nil
        @sealed = false
      end

      def admit(flow)
        unless flow[:supplier_id] == @supplier_id
          raise SupplierMismatch,
                "partition #{@partition_id} belongs to supplier " \
                "#{@supplier_id}; refusing same-named column from " \
                "supplier #{flow[:supplier_id]}"
        end

        raise SealedPartitionError, "#{@partition_id} is sealed" if sealed?

        @flows << flow.dup.freeze
      end

      def seal(sealed_at:)
        @sealed_at = sealed_at
        @sealed = true
        @flows.freeze
        freeze
      end

      def sealed?
        @sealed
      end

      def coordinates
        @flows.map { |flow| flow[:cell_coordinate] }
      end
    end
  end
end
