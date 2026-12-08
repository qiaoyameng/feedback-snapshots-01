# frozen_string_literal: true

require "json"

module Backfill
  class CrashError < StandardError; end

  # The backfill pipeline: real Dry::Schema validation (the hook), then a
  # durable transaction, then the durable confirmation receipt.
  #
  # Crash plans are keyed by [reg, doc_id] so the two processing processes
  # handling the same registration number can crash independently.
  class Pipeline
    attr_reader :processor, :store

    def initialize(processor:, store:, job_log:, crashes: {})
      @processor = processor
      @store = store
      @job_log = job_log
      @crashes = crashes
    end

    def validate(item)
      result = @processor.call(item)
      raise ArgumentError, "invalid item: #{result.errors.to_h}" unless result.success?

      result.to_h
    end

    def execute(record, worker:)
      reg = record[:reg]
      doc_id = record[:origin][:doc_id]
      plan = @crashes[[reg, doc_id]]
      content_hash = Hashing.content_hash(record)

      @job_log.success(stage: "hook", reg: reg, worker: worker)
      raise CrashError, "crash after hook, before store: #{reg}" if plan == :after_hook

      tx = @store.begin_tx
      @store.stage(tx, record, content_hash)
      if plan == :during_commit
        @store.simulate_torn_write!(JSON.generate({t: "com", tx: tx})[0, 10])
        raise CrashError, "crash during commit: #{reg}"
      end
      @store.commit(tx)
      @job_log.success(stage: "store", reg: reg, worker: worker)
      raise CrashError, "crash after store, before confirm: #{reg}" if plan == :after_store

      @store.receipt(tx, reg, content_hash)
      @job_log.success(stage: "confirm", reg: reg, worker: worker)
      record
    end
  end
end
