# frozen_string_literal: true

require 'smarter_csv/ledger/errors'
require 'smarter_csv/ledger/column'
require 'smarter_csv/ledger/contract'
require 'smarter_csv/ledger/typing'
require 'smarter_csv/ledger/precision_policy'
require 'smarter_csv/ledger/endpoint'
require 'smarter_csv/ledger/batch'
require 'smarter_csv/ledger/stream'
require 'smarter_csv/ledger/receiver'
require 'smarter_csv/ledger/emitter'
require 'smarter_csv/ledger/delivery_report'
require 'smarter_csv/ledger/archive'

module SmarterCSV
  # A reversible send/receive ledger (收发账) on top of SmarterCSV.
  #
  # The ledger layer exists for interfaces where values must survive the
  # round trip unchanged and every value must be traceable to its true
  # column identity:
  #
  #  * Contracts are versioned; columns have stable identities independent of
  #    header names and physical positions — same-named columns whose
  #    physical order swapped between contract versions stay distinguishable.
  #  * Identifiers and leading zeros are preserved literally; amounts are
  #    exact BigDecimals; quantities are Integers. "01E3" stays a literal
  #    identifier unless a quantity column explicitly opts into scientific
  #    notation.
  #  * Precision grants are append-only and batch-scoped: a later, wider
  #    grant changes only what applies to later batches/columns; historical
  #    batches remain queryable under their original scope.
  #  * Emitting to an endpoint never changes a value to make it fit: a value
  #    outside the granted precision raises UnemittableValueError naming the
  #    column, and rejections are scoped to a single (contract, batch,
  #    endpoint) triple.
  #  * The archive stores one CSV + manifest per batch and supports partial
  #    correction that re-reads only the affected contracts and fields.
  #
  # Example:
  #   ledger = SmarterCSV::Ledger.new
  #   ledger.register_contract(id: 'C-1', version: 1, columns: [
  #     { id: :zip,    name: 'zip',    type: :identifier },
  #     { id: :amount, name: 'amount', type: :amount },
  #   ])
  #   ledger.policy.grant(endpoint: :counter, contract: 'C-1', column: :amount, scale: 2, significant_digits: 16)
  #   batch = ledger.receive('C-1', 'incoming.csv', batch_seq: 1)
  #   report = ledger.deliver(batch, endpoints: [counter_endpoint, archive_endpoint])
  class Ledger
    attr_reader :policy, :archive

    def initialize(policy: nil, archive: nil)
      @policy = policy || PrecisionPolicy.new
      @contracts = {}
      self.archive = archive if archive
    end

    def archive=(archive)
      @archive = archive
      archive.registry = self if archive
    end

    # Register a Contract (or build one from kwargs: id:, version:, columns:).
    # Re-registering the same id+version replaces the previous definition.
    def register_contract(contract = nil, **kwargs)
      contract ||= Contract.new(kwargs.delete(:id), **kwargs)
      @contracts[[contract.id, contract.version]] = contract
      contract
    end

    # Look up a registered contract. Without `version:`, the highest
    # registered version is returned.
    def contract(id, version: nil)
      if version.nil?
        versions = @contracts.keys.select { |(contract_id, _)| contract_id == id.to_s }.map(&:last)
        raise UnknownContract, "unknown contract #{id.inspect}" if versions.empty?

        version = versions.max
      end
      @contracts.fetch([id.to_s, version]) do
        raise UnknownContract, "unknown contract #{id.inspect} version #{version.inspect}"
      end
    end

    # Receive a CSV batch for a contract. `contract_ref` is a Contract or a
    # registered contract id (pass `version:` to pin a specific version).
    def receive(contract_ref, input, version: nil, **options)
      Receiver.new.receive(resolve_contract(contract_ref, version), input, **options)
    end

    # Receive an in-memory batch (Array of Hashes keyed by column id).
    def receive_rows(contract_ref, hashes, version: nil, **options)
      Receiver.new.receive_rows(resolve_contract(contract_ref, version), hashes, **options)
    end

    # Emit a batch to one endpoint; raises Ledger::Error on scope or
    # precision conflicts.
    def emit(batch, endpoint, **options)
      Emitter.new(@policy).emit(batch, endpoint, **options)
    end

    # Deliver one or more batches to several endpoints. Every
    # (batch, endpoint) pair gets its own outcome — a rejection for one pair
    # never affects the others. Returns a DeliveryReport.
    def deliver(batches, endpoints:)
      batches = [batches] if batches.is_a?(Batch)
      report = DeliveryReport.new
      batches.each do |batch|
        endpoints.each do |endpoint|
          output = emit(batch, endpoint)
          report.record_delivery(batch: batch, endpoint: endpoint, output: output)
        rescue Error => e
          report.record_rejection(batch: batch, endpoint: endpoint, error: e)
        end
      end
      report
    end

    # Publish batches to endpoints and persist every delivered output to the
    # archive. Rejected (contract, endpoint) pairs are recorded in the report
    # and touch nothing — previously published batches remain readable.
    def publish(batches, endpoints:)
      report = deliver(batches, endpoints: endpoints)
      if @archive
        report.deliveries.each do |delivery|
          @archive.store(delivery[:batch], delivery[:endpoint_object], csv: delivery[:output], policy: @policy)
        end
      end
      report
    end

    private

    def resolve_contract(contract_ref, version)
      contract_ref.is_a?(Contract) ? contract_ref : contract(contract_ref, version: version)
    end
  end
end
