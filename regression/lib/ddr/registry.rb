# frozen_string_literal: true

require_relative "dictionary"

module DDR
  # One compiled entry generation.  The registry retains every generation for
  # the lifetime of the process so previously compiled entries ("旧实例") stay
  # callable and keep producing their original receipts.
  class Generation
    attr_reader :id, :entry_key, :profile, :sequence, :processor,
                :spec_fingerprint, :behavior_fingerprint, :revision_label

    def initialize(id:, entry_key:, profile:, sequence:, processor:,
                   spec_fingerprint:, behavior_fingerprint:, revision_label:)
      @id = id
      @entry_key = entry_key
      @profile = profile
      @sequence = sequence
      @processor = processor
      @spec_fingerprint = spec_fingerprint
      @behavior_fingerprint = behavior_fingerprint
      @revision_label = revision_label
    end

    def call(input)
      processor.call(input)
    end

    def inspect
      "#<DDR::Generation #{id} #{entry_key}##{profile} #{revision_label}>"
    end
  end

  # A long-lived consumer bound to a specific retained generation.  Models the
  # callers in the process that still use previously compiled entries after a
  # refresh published newer generations.
  class LegacyCaller
    attr_reader :name, :generation

    def initialize(name, generation)
      @name = name
      @generation = generation
    end

    def call(input)
      generation.call(input)
    end
  end

  class EntryRegistry
    def initialize
      @generations = []
      @latest = {}
      @callers = []
      @sequence = 0
    end

    def publish(entry_key:, profile:, processor:, spec_fingerprint:,
                behavior_fingerprint:, revision_label:)
      @sequence += 1
      generation = Generation.new(
        id: format("GEN-%04d", @sequence),
        entry_key: entry_key,
        profile: profile,
        sequence: @sequence,
        processor: processor,
        spec_fingerprint: spec_fingerprint,
        behavior_fingerprint: behavior_fingerprint,
        revision_label: revision_label
      )
      @generations << generation
      @latest[[entry_key, profile]] = generation
      generation
    end

    def latest(entry_key, profile)
      @latest.fetch([entry_key, profile])
    end

    def latest?(entry_key, profile)
      @latest.key?([entry_key, profile])
    end

    def generations
      @generations.dup
    end

    def generations_for(entry_key)
      @generations.select { |generation| generation.entry_key == entry_key }
    end

    def pin_caller(name, generation)
      caller = LegacyCaller.new(name, generation)
      @callers << caller
      caller
    end

    def callers
      @callers.dup
    end

    def size
      @generations.size
    end
  end

  # One refresh decision per dependent entry.
  RefreshDecision = Struct.new(:plan, :outcome, :generation, keyword_init: true) do
    def recompiled?
      outcome == :recompiled
    end

    def skipped?
      outcome == :skipped_unchanged
    end
  end

  RefreshOutcome = Struct.new(:decisions, :changed_fragment_ids, :total_plans, keyword_init: true) do
    def recompiled
      decisions.select(&:recompiled?)
    end

    def skipped
      decisions.select(&:skipped?)
    end

    def dependent_plans
      decisions.map(&:plan)
    end

    def untouched_count
      total_plans - decisions.size
    end

    def counts
      {
        total: total_plans,
        dependent: decisions.size,
        recompiled: recompiled.size,
        skipped_unchanged: skipped.size,
        untouched: untouched_count
      }
    end
  end

  # Dependency-aware incremental refresh.
  #
  # 1. Entries whose chain references a changed fragment are dirty by dependency.
  # 2. A dirty entry is recompiled only when its resolved dictionary fingerprint
  #    actually changes (a changed slot that is fully shadowed by a later
  #    same-name override leaves the resolved rule unchanged).
  # 3. Each recompiled entry gets a new retained generation; untouched and
  #    skipped instances keep their Processor object and behavior.
  class RefreshManager
    def initialize(registry, compiler)
      @registry = registry
      @compiler = compiler
    end

    def refresh(dictionary, plans, changed_fragment_ids)
      changed = Array(changed_fragment_ids).map(&:to_sym)
      decisions = []

      plans.each do |plan|
        next unless (plan.chain.map(&:to_sym) & changed).any?

        resolved = dictionary.resolve(plan)
        current = @registry.latest(plan.entry_key, plan.profile) if @registry.latest?(plan.entry_key, plan.profile)

        if current && current.spec_fingerprint == resolved.fingerprint
          decisions << RefreshDecision.new(plan: plan, outcome: :skipped_unchanged, generation: current)
          next
        end

        processor = @compiler.processor_for_plan(dictionary, plan)
        behavior_fingerprint = Contract.fingerprint(processor)
        generation = @registry.publish(
          entry_key: plan.entry_key,
          profile: plan.profile,
          processor: processor,
          spec_fingerprint: resolved.fingerprint,
          behavior_fingerprint: behavior_fingerprint,
          revision_label: "refresh-#{changed.join('+')}"
        )
        decisions << RefreshDecision.new(plan: plan, outcome: :recompiled, generation: generation)
      end

      RefreshOutcome.new(
        decisions: decisions,
        changed_fragment_ids: changed,
        total_plans: plans.size
      )
    end
  end
end
