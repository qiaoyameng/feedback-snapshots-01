# frozen_string_literal: true

module HTTParty
  module Reporting
    # Stores receipts per region and keeps the statement each response
    # actually supports. A receipt always names the evidence it relied on,
    # including the old body reused by an expired 304.
    class ReceiptBook
      def initialize(catalog: nil)
        @catalog = catalog
        @receipts = {}
      end

      def store(receipt)
        @receipts[Reporting.region_key(receipt.region)] = receipt
      end

      def record(region:, release:, url:, status:, evidence: nil, state: nil, reason: nil)
        store(Receipt.new(
          region: region,
          release: release,
          url: url,
          status: status,
          evidence: evidence,
          state: state,
          reason: reason
        ))
      end

      def for(region)
        @receipts[Reporting.region_key(region)]
      end

      def all
        @receipts.values
      end

      def confirmed
        all.select(&:delivered?)
      end

      def outstanding
        all.reject(&:delivered?)
      end

      def to_h
        all.map(&:to_h)
      end
    end
  end
end
