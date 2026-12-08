# frozen_string_literal: true

module WarehouseLedger
  # Real Dry::Schema processors for every inbound payload.
  #
  # Two-stage validation is used because this dry-schema build exposes no
  # cross-field +rule+ DSL: a Params processor coerces and checks each field,
  # then a small second processor checks derived booleans that encode the
  # cross-field invariants. Synthetic consistency keys are mapped back to the
  # offending payload field by {#call_roster} and friends.
  class Schemas
    ROSTER_STATUSES = %w[scheduled cancelled].freeze

    # Derived-key => payload key that should own the error message.
    ROSTER_KEY_MAP = {shift_window: :end_time}.freeze
    INTAKE_KEY_MAP = {
      zero_exclusive: :zero_confirmed,
      distinct_parts: :parts
    }.freeze
    TRANSFER_KEY_MAP = {different_warehouses: :to_warehouse}.freeze

    SHIFT_WINDOW_SCHEMA = Dry::Schema.define do
      required(:shift_window).filled(:bool, eql?: true)
    end

    INTAKE_CONSISTENCY_SCHEMA = Dry::Schema.define do
      required(:zero_exclusive).filled(:bool, eql?: true)
      required(:distinct_parts).filled(:bool, eql?: true)
    end

    TRANSFER_CONSISTENCY_SCHEMA = Dry::Schema.define do
      required(:different_warehouses).filled(:bool, eql?: true)
    end

    # @param warehouse_ids [Array<String>] warehouses the ledger knows
    # @return [Schemas]
    def self.build(warehouse_ids)
      new(warehouse_ids)
    end

    def initialize(warehouse_ids)
      ids = warehouse_ids.dup.freeze

      @roster = Dry::Schema.Params do
        required(:warehouse).filled(:string, included_in?: ids)
        required(:shift_name).filled(:string)
        required(:start_time).filled(:time)
        required(:end_time).filled(:time)
        required(:status).filled(:string, included_in?: ROSTER_STATUSES)
        optional(:event_id).maybe(:string)
      end

      @intake = Dry::Schema.Params do
        required(:warehouse).filled(:string, included_in?: ids)
        required(:shift_name).filled(:string)
        required(:occurred_at).filled(:time)
        required(:zero_confirmed).filled(:bool)
        required(:parts).value(:array).each(:filled?, :str?)
        optional(:event_id).maybe(:string)
      end

      @transfer = Dry::Schema.Params do
        required(:transfer_id).filled(:string)
        required(:part_id).filled(:string)
        required(:from_warehouse).filled(:string, included_in?: ids)
        required(:to_warehouse).filled(:string, included_in?: ids)
        required(:to_shift).filled(:string)
        required(:occurred_at).filled(:time)
        optional(:business_day).maybe(:date)
        optional(:reason).maybe(:string)
      end
    end

    # @raise [ValidationError]
    # @return [Hash] coerced, symbol-keyed roster attributes
    def call_roster(payload)
      result = @roster.call(payload)
      raise ValidationError, result unless result.success?

      data = result.to_h
      check!(
        SHIFT_WINDOW_SCHEMA,
        {shift_window: data[:end_time] > data[:start_time]},
        ROSTER_KEY_MAP
      )
      data
    end

    # @raise [ValidationError]
    # @return [Hash] coerced, symbol-keyed intake attributes
    def call_intake(payload)
      normalized = payload.dup
      normalized[:parts] ||= []
      result = @intake.call(normalized)
      raise ValidationError, result unless result.success?

      data = result.to_h
      parts = data[:parts]
      check!(
        INTAKE_CONSISTENCY_SCHEMA,
        {
          zero_exclusive: data[:zero_confirmed] == parts.empty?,
          distinct_parts: parts.uniq.length == parts.length
        },
        INTAKE_KEY_MAP
      )
      data
    end

    # @raise [ValidationError]
    # @return [Hash] coerced, symbol-keyed transfer attributes
    def call_transfer(payload)
      result = @transfer.call(payload)
      raise ValidationError, result unless result.success?

      data = result.to_h
      check!(
        TRANSFER_CONSISTENCY_SCHEMA,
        {different_warehouses: data[:from_warehouse] != data[:to_warehouse]},
        TRANSFER_KEY_MAP
      )
      data
    end

    private

    # Runs a consistency processor and rewrites synthetic keys to real ones.
    def check!(processor, derived, key_map)
      result = processor.call(derived)
      return if result.success?

      mapped = result.errors.to_h.each_with_object({}) do |(key, messages), errors|
        errors[key_map.fetch(key, key)] = messages
      end
      raise ValidationError, ConsistencyResult.new(mapped)
    end

    # Minimal error surface mirroring Dry::Schema::Result#errors.to_h so that
    # ValidationError can render consistency failures uniformly.
    class ConsistencyResult
      def initialize(errors)
        @errors = errors
      end

      def errors
        Receiver.new(@errors)
      end

      class Receiver
        def initialize(errors)
          @errors = errors
        end

        def to_h = @errors
      end
    end
  end
end
