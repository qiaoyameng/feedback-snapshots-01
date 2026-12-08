# frozen_string_literal: true

require "dry/schema"
require_relative "filters"

module DDR
  # Bridges the plain-data dictionary spec to real Dry::Schema DSL objects and
  # compiled Processors.  Every entry exercised by the regression is a genuine
  # Dry::Schema::Processor (never a stub), so type coercion, key filtering,
  # rule paths and failure receipts are the library's real behavior.
  class Compiler
    def initialize(processor_type: Dry::Schema::Params)
      @processor_type = processor_type
    end

    # Compile one dictionary fragment into a Dry::Schema::DSL (not yet called).
    def fragment_dsl(fragment)
      Dry::Schema::DSL.new(processor_type: @processor_type) do
        Compiler.emit_fragment(self, fragment.spec)
      end
    end

    # Compile an entry plan by composing its ordered fragment DSLs as parents.
    # Parent order is preserved, so the adjustable inheritance order is real
    # Dry::Schema parent resolution.
    def processor_for_plan(dictionary, plan)
      parent_dsls = plan.chain.map { |fragment_id| fragment_dsl(dictionary.fetch(fragment_id)) }
      Dry::Schema::DSL.new(processor_type: @processor_type, parent: parent_dsls).call
    end

    # Compile an already-resolved spec (merged keys + accumulated filters) as a
    # single DSL.  Used by receipt evidence verification where the original
    # fragment chain is unavailable but the resolved rule evidence survives.
    def processor_for_resolved(resolved)
      spec = resolved.respond_to?(:to_h) ? resolved.to_h : resolved
      fragment = Fragment.new(id: :resolved_evidence, revision: 1, spec: spec)
      fragment_dsl(fragment).call
    end

    # Emit a fragment spec into a schema DSL receiver.
    def self.emit_fragment(dsl, spec)
      Array(spec[:filters]).each do |filter_spec|
        strategy = filter_spec[:strategy]
        key_name = filter_spec[:name]
        dsl.before(:value_coercer) do |result|
          Filters.apply(strategy, result, key_name)
        end
      end

      Array(spec[:keys]).each do |key_spec|
        emit_key(dsl, key_spec)
      end
    end

    # Emit one key spec against a schema DSL (the outer DSL with #required).
    def self.emit_key(dsl, key_spec)
      presence = key_spec[:presence] || :required
      macro = dsl.public_send(presence, key_spec[:name])
      emit_macro(macro, key_spec)
    end

    # Emit the rule/type chain on a key macro returned by #required/#optional.
    def self.emit_macro(macro, key_spec)
      if key_spec[:nested] && key_spec[:array]
        macro.array(:hash) do
          Compiler.emit_keys(self, key_spec[:nested])
        end
      elsif key_spec[:nested]
        macro.hash do
          Compiler.emit_keys(self, key_spec[:nested])
        end
      elsif key_spec[:array] && key_spec[:member]
        macro.each(key_spec[:member], **predicate_options(key_spec))
      elsif key_spec[:array]
        macro.value(:array, **predicate_options(key_spec))
      elsif key_spec[:filled] && key_spec[:type]
        macro.filled(key_spec[:type], **predicate_options(key_spec))
      elsif key_spec[:filled]
        macro.filled
      elsif key_spec[:type]
        macro.value(key_spec[:type], **predicate_options(key_spec))
      else
        macro.value(**predicate_options(key_spec))
      end
    end

    def self.emit_keys(dsl, key_specs)
      Array(key_specs).each { |key_spec| emit_key(dsl, key_spec) }
    end

    def self.predicate_options(key_spec)
      Array(key_spec[:predicates]).each_with_object({}) do |(name, argument), options|
        options[name.to_sym] = argument
      end
    end
  end
end
