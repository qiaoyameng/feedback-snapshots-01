# frozen_string_literal: true

require "concurrent/map"

module Dry
  module Schema
    # Stage a dialect switch between processor variants that keep running side by
    # side in the same persistent process.
    #
    # A variant is a processor (Params, JSON or a custom subclass) paired with a
    # stable identifier and a dialect name. Dispatch is by receiving credential,
    # so a message keeps the dialect it was first received with even after a
    # variant is withdrawn, the process restarts, or new variants are added.
    #
    # Processing is exactly-once per credential: once a credential has produced
    # a result, later deliveries return that recorded result instead of calling
    # the processor again. A credential accepted but not completed keeps its
    # dialect and can be replayed after an interruption or restart.
    #
    # @example staged migration and rollback
    #   migration = Dry::Schema.migrate(
    #     {"A-box" => old_a, "B-box" => old_b},
    #     default: "A-box"
    #   )
    #
    #   migration.register("B-kg", new_b)
    #   migration.enable("B-kg")
    #   migration.call("B-1", {"sku" => "B-1", "weight_kg" => "2.5"})
    #
    #   migration.rollback("B-kg")
    #   migration.call("A-1", {"sku" => "A-1", "cartons" => "2"})
    #
    # @api public
    class Migration
      # A processor variant and the dialect it accepts
      #
      # @api public
      Variant = ::Struct.new(:id, :processor, :dialect, :fields, keyword_init: true) do
        # @api public
        def call(input)
          processor.call(input)
        end

        # @api public
        def key_map
          processor.key_map
        end

        # @api public
        def inspect
          "#<Variant #{id} dialect=#{dialect} fields=#{fields.inspect}>"
        end
      end

      # A ledger entry for a credential
      #
      # A fresh entry records the dialect at reception. Once `result` is set the
      # entry is the historical receipt: raw payload, output, and errors are
      # derived lazily so completed credentials stay idempotent.
      #
      # @api public
      class Receipt
        # @api private
        attr_reader :credential, :variant

        # @api private
        attr_accessor :raw

        # @api private
        attr_accessor :result

        # @api private
        def initialize(credential, variant, raw: nil, result: nil, output: nil, errors: nil)
          @credential = credential
          @variant = variant
          @raw = raw
          @result = result
          @output = output
          @errors = errors
        end

        # @api public
        def dialect
          variant.dialect
        end

        # @api public
        def processor
          variant.id
        end

        # @api public
        def fields
          variant.fields
        end

        # @api public
        def done?
          !result.nil? || !@output.nil?
        end

        # @api public
        def output
          @output ||= result.to_h
        end
        alias_method :to_h, :output

        # @api public
        def errors
          @errors ||= result.errors.to_h
        end

        # @api public
        def fingerprint
          @fingerprint ||= Receipt.fingerprint(raw)
        end

        # @api public
        def success?
          errors.empty?
        end

        # @api public
        def failure?
          !success?
        end

        # @api public
        def error?(spec)
          return false if errors.empty?

          target = Path[spec]
          error_paths.any? { |path| path.include?(target) }
        end

        # @api public
        def error_paths
          @error_paths ||= Receipt.paths(errors)
        end

        # @api public
        def replayed
          @replayed ||= Result.new(output: output, errors: errors)
        end

        # Collect the leaf error paths from a nested errors hash
        #
        # @api public
        def self.paths(errors_hash, prefix = [], result = [])
          errors_hash.each do |key, value|
            if value.is_a?(::Hash)
              paths(value, [*prefix, key], result)
            else
              result << Path.new([*prefix, key])
            end
          end

          result
        end

        # Fingerprints are content based so they stay stable across restarts,
        # where Hash#hash is seeded per process.
        #
        # @api public
        def self.fingerprint(input)
          canonicalize(input).inspect
        end

        # @api public
        def self.canonicalize(value)
          case value
          when ::Hash
            value.sort_by { |key, _| key.to_s }.to_h { |key, item| [key.to_s, canonicalize(item)] }
          when ::Array then value.map { |element| canonicalize(element) }
          else value
          end
        end

        # @api public
        def self.from_snapshot(credential, variant, state)
          new(
            credential,
            variant,
            raw: state[:raw],
            output: state[:output],
            errors: state[:errors],
            result: Result.new(output: state[:output], errors: state[:errors])
          )
        end
      end

      # A result reconstructed from a recorded receipt
      #
      # @api public
      class Result
        # @api public
        attr_reader :output, :errors

        # @api private
        def initialize(output:, errors:)
          @output = output
          @errors = errors
        end

        # @api public
        def success?
          errors.empty?
        end

        # @api public
        def failure?
          !success?
        end

        # @api public
        def to_h
          output
        end

        # @api public
        def error?(spec)
          return false if errors.empty?

          target = Path[spec]
          error_paths.any? { |path| path.include?(target) }
        end

        # @api public
        def error_paths
          @error_paths ||= Receipt.paths(errors)
        end
      end

      # @api private
      STRIPES = 64

      # @return [String] dialect used when a credential has no prior binding
      attr_reader :default

      # @return [Symbol] :on while new credentials may be accepted
      attr_reader :state

      # Build a migration with registered processor variants
      #
      # @param [Hash{String=>Dry::Schema::Processor}] processors variant id to processor
      # @param [String, Symbol] default variant serving new credentials
      # @param [Hash] snapshot state previously returned by {#snapshot}
      #
      # @api public
      def initialize(processors, default: nil, snapshot: nil)
        @variants = ::Concurrent::Map.new
        @ledger = ::Concurrent::Map.new
        @enabled = ::Concurrent::Map.new
        @stripes = ::Array.new(STRIPES) { ::Mutex.new }
        @default = (default || processors.keys.first)&.to_s
        @state = :on

        processors.each { |id, processor| register(id, processor) }
        @variants.keys.each { |id| @enabled[id] = true }

        restore(snapshot) if snapshot
      end

      # Register a processor variant under an identifier
      #
      # Variants are inactive until {#enable}. Registration is safe to do while
      # other variants are serving traffic in the same process.
      #
      # @return [Variant]
      #
      # @api public
      def register(id, processor, dialect: nil)
        id = id.to_s
        variant = Variant.new(
          id: id,
          processor: processor,
          dialect: (dialect || id).to_s,
          fields: processor.key_map.to_dot_notation.dup.freeze
        ).freeze

        raise ::ArgumentError, "Variant #{id.inspect} is already registered" if @variants.key?(id)

        @variants[id] = variant
        variant
      end
      alias_method :install, :register

      # Activate a variant for newly received credentials
      #
      # @api public
      def enable(id)
        id = id.to_s
        fetch_variant!(id)
        @enabled[id] = true
        @state = :on
        @variants[id]
      end
      alias_method :activate, :enable

      # Withdraw a variant from new work without disturbing credentials already
      # bound to it
      #
      # @api public
      def rollback(id)
        id = id.to_s
        @enabled.delete(id)
        update_state
        @variants[id]
      end
      alias_method :disable, :rollback

      # Whether a variant accepts new credentials
      #
      # @api public
      def enabled?(id)
        @enabled.key?(id.to_s)
      end

      # Dialect bound to a credential, if it has been received
      #
      # @api public
      def dialect_for(credential)
        @ledger[credential.to_s]&.dialect
      end

      # Suspend acceptance and return credentials that have not completed
      #
      # @return [Array<String>]
      #
      # @api public
      def interrupt
        @state = :off
        unfinished
      end

      # Resume acceptance after an interruption
      #
      # @api public
      def resume
        @state = :on
        self
      end

      # Credentials received but not yet completed
      #
      # @return [Array<String>]
      #
      # @api public
      def unfinished
        @ledger.keys.reject { |key| @ledger[key].done? }.sort
      end

      # Accept a credential and defer processing
      #
      # @api public
      def accept(credential, dialect: nil)
        key = credential.is_a?(::String) ? credential : credential.to_s
        raise ::ArgumentError, "Migration is suspended" if @state.equal?(:off)

        entry_for(key, dialect)
        key
      end
      alias_method :receive, :accept

      # Process an inbound message
      #
      # @param [Symbol, String] credential receiving credential
      # @param [Hash] input raw payload
      # @param [Symbol, String] dialect explicitly requested dialect for a new credential
      #
      # @return [Dry::Schema::Result]
      #
      # @api public
      def call(credential, input, dialect: nil)
        key = credential.is_a?(::String) ? credential : credential.to_s

        raise ::ArgumentError, "Migration is suspended" if @state.equal?(:off)

        entry = entry_for(key, dialect)

        stripe_for(key).synchronize do
          if entry.done?
            return entry.replayed if entry.fingerprint == Receipt.fingerprint(input)

            raise ::ArgumentError,
              "Credential #{key.inspect} already produced a result for a different payload"
          end

          result = entry.variant.call(input)
          entry.raw = deep_dup(input)
          entry.result = result
          result
        end
      end
      alias_method :process, :call
      alias_method :[], :call

      # Replay an unfinished credential with the dialect it is bound to
      #
      # A dialect may be supplied only for a credential that was never bound.
      #
      # @api public
      def replay(credential, input, dialect: nil)
        key = credential.is_a?(::String) ? credential : credential.to_s
        entry = entry_for(key, dialect)

        stripe_for(key).synchronize do
          if entry.done?
            return entry.replayed if entry.fingerprint == Receipt.fingerprint(input)

            raise ::ArgumentError,
              "Credential #{key.inspect} already produced a result for a different payload"
          end

          @state = :on
          result = entry.variant.call(input)
          entry.raw = deep_dup(input)
          entry.result = result
          result
        end
      end

      # Return the receipt recorded for a completed credential
      #
      # A credential accepted but not yet completed still reports its bound
      # dialect and declared fields, with empty output and errors.
      #
      # @return [Receipt, nil]
      #
      # @api public
      def receipt(credential)
        @ledger[credential.to_s]
      end

      # Return all completed receipts
      #
      # @api public
      def receipts
        @ledger.values.select(&:done?).sort_by(&:credential)
      end

      # Look up a registered variant
      #
      # @api public
      def variant(id)
        @variants[id.to_s]
      end

      # All registered variants
      #
      # @api public
      def variants
        @variants.values.sort_by(&:id)
      end

      # Export state for a restart
      #
      # Unfinished entries preserve their dialect; completed entries preserve
      # payload, output, and errors so they are not processed twice.
      #
      # @api public
      def snapshot
        state = {
          version: 1,
          default: @default,
          enabled: @enabled.keys,
          bindings: {},
          receipts: {}
        }

        @ledger.keys.sort.each do |key|
          entry = @ledger[key]

          if entry.done?
            state[:receipts][key] = {
              processor: entry.processor,
              dialect: entry.dialect,
              fingerprint: entry.fingerprint,
              raw: entry.raw,
              output: entry.output,
              errors: entry.errors
            }
          else
            state[:bindings][key] = {
              processor: entry.processor,
              dialect: entry.dialect
            }
          end
        end

        state
      end

      # Restore state produced by {#snapshot}
      #
      # @api private
      def restore(snapshot)
        snapshot = symbolize_keys(snapshot)

        snapshot.fetch(:enabled, []).each { |id| @enabled[id.to_s] = true }

        snapshot.fetch(:bindings, {}).each do |credential, info|
          variant = fetch_variant!(info.fetch(:processor))
          @ledger[credential.to_s] = Receipt.new(credential.to_s, variant)
        end

        snapshot.fetch(:receipts, {}).each do |credential, info|
          variant = fetch_variant!(info.fetch(:processor))
          @ledger[credential.to_s] = Receipt.from_snapshot(credential.to_s, variant, info)
        end

        @default = snapshot.fetch(:default, @default)
        update_state
        self
      end

      private

      # @api private
      def entry_for(key, requested)
        entry = @ledger[key]
        return entry if entry

        variant = resolve(requested)
        candidate = Receipt.new(key, variant)
        @ledger.put_if_absent(key, candidate)
        @ledger[key]
      end

      # @api private
      def stripe_for(key)
        @stripes[key.hash % STRIPES]
      end

      # @api private
      def resolve(requested)
        if requested
          variant = fetch_variant!(requested.to_s)
          unless @enabled.key?(variant.id)
            raise ::ArgumentError, "Variant #{variant.id.inspect} is not enabled"
          end

          return variant
        end

        if @enabled.empty?
          raise ::ArgumentError, "No active dialect for new credentials"
        end

        @variants.values.select { |variant| @enabled.key?(variant.id) }
          .sort_by { |variant| variant.id == @default ? 0 : 1 }
          .first
      end

      # @api private
      def fetch_variant!(id)
        @variants.fetch(id.to_s) do
          raise ::ArgumentError, "Unknown variant #{id.inspect}"
        end
      end

      # @api private
      def update_state
        @state = @enabled.empty? ? :off : :on
      end

      # @api private
      def deep_dup(value)
        case value
        when ::Hash then value.each_with_object({}) { |(k, v), hash| hash[k] = deep_dup(v) }
        when ::Array then value.map { |element| deep_dup(element) }
        else value
        end
      end

      # @api private
      def symbolize_keys(value)
        case value
        when ::Hash
          value.each_with_object({}) { |(k, v), hash| hash[k.to_sym] = symbolize_keys(v) }
        when ::Array then value.map { |element| symbolize_keys(element) }
        else value
        end
      end
    end
  end
end
