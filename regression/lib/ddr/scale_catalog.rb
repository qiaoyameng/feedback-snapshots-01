# frozen_string_literal: true

require_relative "dictionary"
require_relative "compiler"
require_relative "registry"
require_relative "canonical"

module DDR
  # Generates and drives the >=500 real entry-point catalog:
  #
  #   * 6 shared parent fragments (SP0..SP5) reused by every entry;
  #   * 520 distinct EntryPlan records E000..E519, each compiled to a real
  #     Dry::Schema::Processor with its own override fragment and a rotating
  #     palette of different nested rules / array types / filters;
  #   * one refresh-target fragment PT that 130 entries depend on:
  #       - 65 entries (i % 8 == 0) inherit PT's :target_metric rule live;
  #       - 65 entries (i % 8 == 1) shadow :target_metric in their own override,
  #         so a PT change leaves their resolved rule fingerprint unchanged;
  #       - 390 entries do not depend on PT at all.
  module Scale
    ENTRY_COUNT = 520
    PARENT_COUNT = 6
    TARGET_ID = :pt_refresh_target
    TARGET_KEY = :target_metric

    def self.parent_spec(index)
      {
        keys: [
          { name: :"sp#{index}_label", presence: :required, type: :string, filled: true },
          { name: :"sp#{index}_scores", presence: :required, array: true, member: :integer,
            predicates: { gt: 0 } }
        ],
        filters: []
      }
    end

    def self.target_spec(gt:)
      {
        keys: [
          { name: TARGET_KEY, presence: :required, type: :integer, filled: true,
            predicates: { gt: gt } }
        ],
        filters: []
      }
    end

    # Per-entry override with a deterministic rule palette.  Shadow-group
    # overrides redefine :target_metric with a stronger own rule.
    def self.override_spec(index, shadow_target:)
      palette = index % 6
      keys = [
        { name: :"e#{index}_tag", presence: :required, type: :string, filled: true }
      ]

      case palette
      when 0
        keys << { name: :"e#{index}_nums", presence: :required, array: true, member: :integer,
                  predicates: { gt: 0 } }
      when 1
        keys << { name: :"e#{index}_tags", presence: :required, array: true, member: :string }
      when 2
        keys << { name: :"e#{index}_ratio", presence: :required, type: :float, filled: true }
      when 3
        keys << {
          name: :"e#{index}_lines", presence: :required, array: true,
          nested: [
            { name: :sku, presence: :required, type: :string, filled: true },
            { name: :qty, presence: :required, type: :integer, filled: true, predicates: { gt: 0 } }
          ]
        }
      when 4
        keys << { name: :"e#{index}_code", presence: :required, type: :string, filled: true,
                  predicates: { format: /\A[A-Z0-9-]+\z/ } }
      else
        keys << { name: :"e#{index}_count", presence: :required, type: :integer, filled: true,
                  predicates: { gt: 0 } }
      end

      if shadow_target
        keys << { name: TARGET_KEY, presence: :required, type: :integer, filled: true,
                  predicates: { gt: 100 } }
      end

      { keys: keys, filters: [] }
    end

    def self.target_group?(index)
      index % 8 == 0
    end

    def self.shadow_group?(index)
      index % 8 == 1
    end

    def self.plan_for(index)
      chain = [
        :"sp#{index % PARENT_COUNT}",
        :"sp#{(index + 3) % PARENT_COUNT}"
      ]
      chain << TARGET_ID if target_group?(index) || shadow_group?(index)
      chain << :"ov#{index}"

      EntryPlan.new(entry_key: :"E#{format('%03d', index)}", profile: :current, chain: chain)
    end

    def self.plans(count: ENTRY_COUNT)
      count.times.map { |index| plan_for(index) }
    end

    # Build a valid input for a resolved spec so the catalog smoke test can
    # prove every one of the 520 real Processors accepts a coherent payload.
    module InputFactory
      module_function

      def valid_value(key_spec)
        if key_spec[:nested]
          if key_spec[:array]
            [{ sku: "SKU-1", qty: 2 }]
          else
            nested_hash(key_spec[:nested])
          end
        elsif key_spec[:array]
          array_value(key_spec)
        else
          scalar_value(key_spec)
        end
      end

      def nested_hash(key_specs)
        key_specs.each_with_object({}) do |key_spec, acc|
          acc[key_spec[:name]] = valid_value(key_spec)
        end
      end

      def array_value(key_spec)
        case key_spec[:member]
        when :integer then integer_values_for(key_spec, count: 2)
        when :float then [1.5, 2.5]
        when :string then string_values_for(key_spec, count: 2)
        else [1]
        end
      end

      def scalar_value(key_spec)
        case key_spec[:type]
        when :integer then integer_value_for(key_spec)
        when :float then float_value_for(key_spec)
        when :string then string_for(key_spec)
        else "x"
        end
      end

      def integer_value_for(key_spec)
        gt = predicate_argument(key_spec, :gt)
        return gt + 10 if gt.is_a?(Integer)

        min = predicate_argument(key_spec, :min)
        return min + 10 if min.is_a?(Integer)

        42
      end

      def integer_values_for(key_spec, count:)
        gt = predicate_argument(key_spec, :gt)
        base = gt.is_a?(Integer) ? gt + 1 : 1
        count.times.map { |offset| base + offset }
      end

      def float_value_for(key_spec)
        gt = predicate_argument(key_spec, :gt)
        gt.is_a?(Numeric) ? gt + 1.5 : 1.5
      end

      def string_values_for(key_spec, count:)
        Array.new(count) { string_for(key_spec) }
      end

      def predicate_argument(key_spec, name)
        Array(key_spec[:predicates]).each do |predicate_name, argument|
          return argument if predicate_name.to_sym == name
        end
        nil
      end

      def string_for(key_spec)
        if Array(key_spec[:predicates]).any? { |name, _| name.to_sym == :format }
          "ABC-1"
        else
          "value"
        end
      end

      def valid_input(resolved)
        resolved.keys.each_with_object({}) do |key_spec, acc|
          acc[key_spec[:name]] = valid_value(key_spec)
        end
      end
    end
  end

  # Owns the scale dictionary, the published registry and the refresh/perf
  # protocol.
  class ScaleCatalog
    attr_reader :dictionary, :registry, :compiler, :plans

    def initialize(count: Scale::ENTRY_COUNT)
      @count = count
      @compiler = Compiler.new
      @dictionary = Dictionary.new
      @registry = EntryRegistry.new
      @plans = Scale.plans(count: count)
      install_fragments!
      publish_all!
    end

    def entry_generation(index)
      plan = @plans[index]
      @registry.latest(plan.entry_key, plan.profile)
    end

    def smoke_all_valid_inputs
      failures = []
      @plans.each_with_index do |plan, index|
        resolved = @dictionary.resolve(plan)
        input = Scale::InputFactory.valid_input(resolved)
        result = entry_generation(index).call(input)
        unless result.success?
          failures << { entry: plan.entry_key, errors: Canonical.receipt_errors(result), input: input }
        end
      end
      failures
    end

    # Time a same-process full rebuild of every entry plan from the current
    # dictionary state.  Returns the best (minimum) of several rounds.
    def full_rebuild_ms(rounds: 3)
      warmup
      times = rounds.times.map do
        milliseconds { @plans.each { |plan| @compiler.processor_for_plan(@dictionary, plan) } }
      end
      times.min
    end

    # Apply the PT change and run the dependency+behavior refresh.
    def refresh_target!(gt:)
      @dictionary.update(id: Scale::TARGET_ID, spec: Scale.target_spec(gt: gt))
      RefreshManager.new(@registry, @compiler)
                    .refresh(@dictionary, @plans, [Scale::TARGET_ID])
    end

    # Full benchmark protocol in one process:
    #   1. functional PT change gt0 -> gt5 (counts the real refresh decisions);
    #   2. time a complete 520-entry rebuild in the mutated state;
    #   3. time three real toggle refreshes (each changes PT content, so the
    #      live-dependent subset is recompiled);
    #   4. leave the catalog at gt5 with a final refresh.
    def benchmark_refresh
      functional = refresh_target!(gt: 5)
      full_ms = full_rebuild_ms(rounds: 3)

      current_gt = 5
      local_times = 3.times.map do
        next_gt = current_gt.zero? ? 5 : 0
        sample = milliseconds do
          @dictionary.update(id: Scale::TARGET_ID, spec: Scale.target_spec(gt: next_gt))
          RefreshManager.new(@registry, @compiler)
                        .refresh(@dictionary, @plans, [Scale::TARGET_ID])
        end
        current_gt = next_gt
        sample
      end

      final_outcome = refresh_target!(gt: 5)

      {
        functional: functional,
        final_outcome: final_outcome,
        full_ms: full_ms,
        local_ms: local_times.min,
        local_times_ms: local_times,
        ratio: (local_times.min / full_ms.to_f).round(3)
      }
    end

    private

    def install_fragments!
      Scale::PARENT_COUNT.times do |index|
        @dictionary.add(Fragment.new(id: :"sp#{index}", revision: 1, spec: Scale.parent_spec(index)))
      end
      @dictionary.add(Fragment.new(id: Scale::TARGET_ID, revision: 1, spec: Scale.target_spec(gt: 0)))
      @plans.each do |plan|
        override_id = plan.chain.last
        index = override_id.to_s.sub("ov", "").to_i
        shadow = Scale.shadow_group?(index)
        @dictionary.add(Fragment.new(id: override_id, revision: 1,
                                     spec: Scale.override_spec(index, shadow_target: shadow)))
      end
    end

    def publish_all!
      @plans.each do |plan|
        resolved = @dictionary.resolve(plan)
        processor = @compiler.processor_for_plan(@dictionary, plan)
        @registry.publish(
          entry_key: plan.entry_key,
          profile: plan.profile,
          processor: processor,
          spec_fingerprint: resolved.fingerprint,
          behavior_fingerprint: Contract.fingerprint(processor),
          revision_label: "scale-v1"
        )
      end
    end

    def warmup
      10.times do |index|
        plan = @plans[index]
        @compiler.processor_for_plan(@dictionary, plan)
      end
    end

    def milliseconds
      start = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      yield
      ((Process.clock_gettime(Process::CLOCK_MONOTONIC) - start) * 1000.0).round(2)
    end
  end
end
