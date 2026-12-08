# frozen_string_literal: true

require_relative "dictionary"
require_relative "compiler"
require_relative "registry"
require_relative "canonical"

module DDR
  # The headline regression scenario:
  #
  #   one shared parent definition (:parent_line)
  #     -> branch :typed_array   (reads the same array with a different element type)
  #     -> branch :pruned_array  (drops original array items, shifting receipt paths)
  #   both branches resolve into the SAME logical entry key :invoice_items,
  #   and every compiled generation is retained in the process registry.
  module Headline
    ENTRY_KEY = :invoice_items
    PROFILE_ALPHA = :typed_array
    PROFILE_BETA = :pruned_array

    FRAGMENT_PARENT = :parent_line
    FRAGMENT_ALPHA = :branch_typed
    FRAGMENT_BETA = :branch_pruned

    # Common incoming data: both branches return the identical value here.
    COMMON_INPUT = { order_no: "PO-7", items: %w[1 2 3] }.freeze

    # Alpha type divergence: numeric strings with one non-integer member.
    ALPHA_TYPE_INPUT = { order_no: "PO-1", items: %w[10 bad 20] }.freeze

    # Beta pruning + index shift: "junk" at original index 1 is dropped, the
    # failing zero is original index 2 but is reported at pruned index 1.
    BETA_SHIFT_INPUT = { order_no: "PO-9", items: %w[10 junk 0 30] }.freeze
    BETA_SHIFT_KEEP_MAP = [0, 2, 3].freeze

    # Alpha mutation probe: zero is accepted by alpha v1 (integer only).
    ALPHA_ZERO_INPUT = { order_no: "PO-3", items: %w[1 0 3] }.freeze

    # Beta strict mutation probe: five original items, one dropped; the two
    # small survivors fail the tightened gt threshold at shifted indices.
    BETA_STRICT_INPUT = { order_no: "PO-4", items: %w[10 junk 1 0 30] }.freeze
    BETA_STRICT_KEEP_MAP = [0, 2, 3, 4].freeze

    # Parent dictionary contract: the canonical array is a string array.
    def self.parent_spec
      {
        keys: [
          { name: :order_no, presence: :required, type: :string, filled: true },
          { name: :items, presence: :required, array: true, member: :string }
        ],
        filters: []
      }
    end

    # Type branch override: same duplicate key :items, integer element reading.
    def self.alpha_spec(member: :integer, predicates: {})
      {
        keys: [
          { name: :items, presence: :required, array: true, member: member, predicates: predicates }
        ],
        filters: []
      }
    end

    # Filter branch override: prune non-numeric members before integer rules.
    def self.beta_spec(gt: 0, strategy: :prune_numeric)
      {
        keys: [
          { name: :items, presence: :required, array: true, member: :integer, predicates: { gt: gt } }
        ],
        filters: [
          { name: :items, strategy: strategy }
        ]
      }
    end
  end

  # Builds the headline dictionary + registry and applies independent branch
  # changes.  Each mutation method touches exactly one branch fragment and
  # republishes only that profile; the other profile's Processor is untouched.
  class World
    attr_reader :dictionary, :registry, :compiler, :order_profile,
                :alpha_caller, :beta_caller

    def initialize(order_profile: :override_last)
      @compiler = Compiler.new
      @dictionary = Dictionary.new
      @registry = EntryRegistry.new
      @order_profile = order_profile
      install_fragments!
      publish_profile(Headline::PROFILE_ALPHA, "v1-baseline")
      publish_profile(Headline::PROFILE_BETA, "v1-baseline")
      pin_legacy_callers!
    end

    def chain_for(profile)
      branch_id =
        if profile == Headline::PROFILE_ALPHA
          Headline::FRAGMENT_ALPHA
        else
          Headline::FRAGMENT_BETA
        end

      case @order_profile
      when :override_last
        [Headline::FRAGMENT_PARENT, branch_id]
      when :parent_last
        [branch_id, Headline::FRAGMENT_PARENT]
      else
        raise ArgumentError, "unknown inheritance order profile: #{@order_profile.inspect}"
      end
    end

    def plan_for(profile)
      EntryPlan.new(entry_key: Headline::ENTRY_KEY, profile: profile, chain: chain_for(profile))
    end

    def current(profile)
      @registry.latest(Headline::ENTRY_KEY, profile)
    end

    def generations_for(profile)
      @registry.generations_for(Headline::ENTRY_KEY).select { |generation| generation.profile == profile }
    end

    # Independently change branch A: integer reading -> numeric-string format
    # reading (the type dimension changes; no filter is introduced).
    def change_alpha_to_string_format!
      spec = Headline.alpha_spec(member: :string, predicates: { format: /\A\d+\z/ })
      @dictionary.update(id: Headline::FRAGMENT_ALPHA, spec: spec)
      publish_profile(Headline::PROFILE_ALPHA, "v2-alpha-string-format")
    end

    # Independently change branch B: tighten the per-element threshold.
    def change_beta_threshold!(gt: 2)
      spec = Headline.beta_spec(gt: gt)
      @dictionary.update(id: Headline::FRAGMENT_BETA, spec: spec)
      publish_profile(Headline::PROFILE_BETA, "v2-beta-gt-#{gt}")
    end

    private

    def install_fragments!
      @dictionary.add(Fragment.new(id: Headline::FRAGMENT_PARENT, revision: 1, spec: Headline.parent_spec))
      @dictionary.add(Fragment.new(id: Headline::FRAGMENT_ALPHA, revision: 1, spec: Headline.alpha_spec))
      @dictionary.add(Fragment.new(id: Headline::FRAGMENT_BETA, revision: 1, spec: Headline.beta_spec))
    end

    def publish_profile(profile, label)
      plan = plan_for(profile)
      resolved = @dictionary.resolve(plan)
      processor = @compiler.processor_for_plan(@dictionary, plan)
      @registry.publish(
        entry_key: Headline::ENTRY_KEY,
        profile: profile,
        processor: processor,
        spec_fingerprint: resolved.fingerprint,
        behavior_fingerprint: Contract.fingerprint(processor),
        revision_label: label
      )
    end

    def pin_legacy_callers!
      @alpha_caller = @registry.pin_caller("legacy-caller-#{Headline::PROFILE_ALPHA}-v1", current(Headline::PROFILE_ALPHA))
      @beta_caller = @registry.pin_caller("legacy-caller-#{Headline::PROFILE_BETA}-v1", current(Headline::PROFILE_BETA))
    end
  end

  # Fixtures for adjustable inheritance order and duplicate names.
  module OrderMatrix
    module_function

    # Three fragments all defining the same duplicate key :dup with distinct
    # rules; the chain permutation decides the winning resolution.
    def duplicate_key_permutation(order)
      dictionary = Dictionary.new
      dictionary.add(Fragment.new(id: :f_string, revision: 1,
                                  spec: { keys: [{ name: :dup, type: :string, filled: true }], filters: [] }))
      dictionary.add(Fragment.new(id: :f_integer_array, revision: 1,
                                  spec: { keys: [{ name: :dup, array: true, member: :integer }], filters: [] }))
      dictionary.add(Fragment.new(id: :f_float, revision: 1,
                                  spec: { keys: [{ name: :dup, type: :float, filled: true }], filters: [] }))

      plan = EntryPlan.new(entry_key: :duplicate_entry, profile: :permutation, chain: order)
      compiler = Compiler.new
      processor = compiler.processor_for_plan(dictionary, plan)
      resolved = dictionary.resolve(plan)
      { dictionary: dictionary, plan: plan, processor: processor, resolved: resolved }
    end

    # Same field name :name at two different nested paths; receipts must keep
    # the paths distinct instead of conflating the duplicate-name inputs.
    def same_name_different_paths_processor
      Compiler.new.processor_for_resolved(
        keys: [
          { name: :name, presence: :required, type: :string, filled: true },
          {
            name: :customer, presence: :required,
            nested: [{ name: :name, presence: :required, type: :string, filled: true }]
          }
        ],
        filters: []
      )
    end
  end
end
