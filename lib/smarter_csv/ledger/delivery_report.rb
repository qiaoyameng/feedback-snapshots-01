# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # Outcome of a deliver/publish run. Rejections are scoped to a single
    # (contract, batch, endpoint) triple — a contract that cannot be emitted
    # to one endpoint never blocks other endpoints or other contracts.
    class DeliveryReport
      attr_reader :deliveries, :rejections

      def initialize
        @deliveries = []
        @rejections = []
      end

      def record_delivery(batch:, endpoint:, output:)
        @deliveries << {
          contract_id: batch.contract.id,
          batch_seq: batch.batch_seq,
          endpoint: endpoint.name,
          endpoint_object: endpoint,
          output: output,
          batch: batch,
        }
      end

      def record_rejection(batch:, endpoint:, error:)
        @rejections << {
          contract_id: batch.contract.id,
          batch_seq: batch.batch_seq,
          endpoint: endpoint.name,
          error: error,
        }
      end

      def ok?
        @rejections.empty?
      end

      def delivered_to?(endpoint)
        @deliveries.any? { |delivery| delivery[:endpoint] == endpoint.to_sym }
      end

      def output_for(contract_id, endpoint)
        delivery = @deliveries.find { |d| d[:contract_id] == contract_id.to_s && d[:endpoint] == endpoint.to_sym }
        delivery && delivery[:output]
      end

      def rejection_for(contract_id, endpoint)
        @rejections.find { |r| r[:contract_id] == contract_id.to_s && r[:endpoint] == endpoint.to_sym }
      end
    end
  end
end
