# frozen_string_literal: true

require_relative "canonical"

module DDR
  # A named, revisioned fragment of the data dictionary.
  #
  # A fragment spec is plain data:
  #   {
  #     keys:    [ key_spec, ... ],   # ordered key rules (last same-name wins on merge)
  #     filters: [ { name: :items, strategy: :prune_numeric }, ... ]
  #   }
  #
  # A key spec looks like:
  #   { name: :items, presence: :required,
  #     array: true, member: :integer,          # array of scalars, member rules via #each
  #     type: :string, filled: true,            # scalar key
  #     predicates: { gt: 0, min_size: 1 },     # predicate name => argument
  #     nested: [ key_spec, ... ] }             # array(:hash)/hash nested keys
  class Fragment
    attr_reader :id, :revision, :spec

    def initialize(id:, revision:, spec:)
      @id = id
      @revision = revision
      @spec = spec
    end

    def fingerprint
      Canonical.fingerprint(@spec)
    end
  end

  # A logical dictionary entry ("实际入口") bound to an ordered chain of
  # fragment ids.  The chain order is the adjustable inheritance order:
  # later fragments override same-name keys of earlier ones, mirroring
  # Dry::Schema::DSL parent merge semantics.
  EntryPlan = Struct.new(:entry_key, :profile, :chain, keyword_init: true) do
    def id
      [entry_key, profile].compact.map(&:to_s).join("#")
    end
  end

  # The merged dictionary record an entry compiles from.
  ResolvedSpec = Struct.new(:chain, :revisions, :keys, :filters, :fingerprint, keyword_init: true)

  # The in-process data dictionary: fragments plus ordered resolution.
  class Dictionary
    def initialize
      @fragments = {}
    end

    def add(fragment)
      @fragments[fragment.id] = fragment
      self
    end

    def fetch(id)
      @fragments.fetch(id)
    end

    def has?(id)
      @fragments.key?(id)
    end

    def update(id:, spec:)
      previous = fetch(id)
      add(Fragment.new(id: id, revision: previous.revision + 1, spec: spec))
      previous.revision + 1
    end

    def revision_of(id)
      fetch(id).revision
    end

    # Resolve an entry plan by merging the ordered fragment chain.
    # Same-name key specs are replaced wholesale (Dry::Schema rule/type merge
    # is last-wins per key); filter callbacks accumulate in chain order.
    def resolve(plan)
      merged_keys = {}
      filters = []
      revisions = {}

      plan.chain.each do |fragment_id|
        fragment = fetch(fragment_id)
        revisions[fragment_id] = fragment.revision
        fragment.spec[:keys].each do |key_spec|
          merged_keys[key_spec[:name]] = key_spec
        end
        fragment.spec[:filters].each do |filter_spec|
          filters << filter_spec
        end
      end

      # The content fingerprint covers only the resolved rule data that the
      # compiler consumes (merged key specs + accumulated filters).  Fragment
      # revisions are tracked separately so a revision bump alone (or a changed
      # slot fully shadowed by a later same-name override) does not look like
      # a behavior change.
      resolved_keys = merged_keys.values
      content = { keys: resolved_keys, filters: filters }

      ResolvedSpec.new(
        chain: plan.chain.dup,
        revisions: revisions,
        keys: resolved_keys,
        filters: filters,
        fingerprint: Canonical.fingerprint(content)
      )
    end
  end

  # Observable contract of a compiled Dry::Schema Processor: its coerced type
  # map, key map and rule AST.  Used as a behavior fingerprint so a refresh
  # can confirm whether a recompiled instance actually changed behavior.
  module Contract
    module_function

    def signature(processor)
      {
        types: processor.types.transform_keys(&:to_s).transform_values { |type| type.inspect },
        key_map: processor.key_map.map(&:dump),
        ast: normalize_ast(processor.to_ast)
      }
    end

    def fingerprint(processor)
      Canonical.fingerprint(signature(processor))
    end

    def normalize_ast(node)
      undefined = defined?(Dry::Core::Constants::Undefined) ? Dry::Core::Constants::Undefined : nil
      case node
      when Array
        node.map { |item| normalize_ast(item) }
      when Hash
        node.each_with_object({}) { |(key, value), acc| acc[key.to_s] = normalize_ast(value) }
      when Regexp
        { "__regexp__" => node.source, "options" => node.options }
      when Symbol
        node.to_s
      when String, Integer, Float, TrueClass, FalseClass, NilClass
        node
      else
        if undefined && node.equal?(undefined)
          "__undefined__"
        else
          node.class.name.to_s
        end
      end
    end
  end
end
