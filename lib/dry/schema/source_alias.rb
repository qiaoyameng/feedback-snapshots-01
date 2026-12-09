# frozen_string_literal: true

module Dry
  module Schema
    # A source alias describes an alternative input key for a canonical schema key
    #
    # Aliases are opt-in: they only take part in input processing when
    # `config.source_aliases` is enabled for the schema.
    #
    # @api private
    class SourceAlias
      # @return [Symbol, String, nil] Alternative input key name
      attr_reader :name

      # @return [#call, Symbol, Hash, nil] Optional condition guarding the alias
      attr_reader :condition

      # @return [Boolean, Symbol, nil] Whether the alias may override a canonical value
      attr_reader :override

      # @return [#call, nil] Dynamic alias resolver
      attr_reader :resolver

      # @api private
      def initialize(name, condition: nil, override: nil, resolver: nil)
        @name = name
        @condition = condition
        @override = override
        @resolver = resolver
      end

      # Turn a `source:` specification into a list of aliases
      #
      # @api private
      def self.cast(spec, condition: nil, override: nil)
        return EMPTY_ARRAY if spec.nil? || spec == false
        return [spec] if spec.is_a?(self)

        if spec.respond_to?(:call) && !spec.is_a?(::Hash) && !spec.is_a?(::Array)
          return [new(nil, condition: condition, override: override, resolver: spec)]
        end

        case spec
        when ::Array
          spec.flat_map { |item| cast(item, condition: condition, override: override) }
        when ::Hash
          cast_hash(spec, condition: condition, override: override)
        when ::Symbol, ::String
          [new(spec, condition: condition, override: override)]
        else
          [new(spec, condition: condition, override: override)]
        end
      end

      # @api private
      def self.cast_hash(spec, condition: nil, override: nil)
        if single_spec?(spec)
          name = spec.key?(:name) ? spec[:name] : spec.key?(:key) ? spec[:key] : spec[:source]
          return [] if name.nil? || name == false

          return cast(
            name,
            condition: spec.fetch(:if, spec.fetch(:when, spec.fetch(:condition, condition))),
            override: spec.fetch(:override, override)
          )
        end

        spec.map { |key, value|
          if value.is_a?(::Hash)
            next cast(
              {name: key, **value},
              condition: condition,
              override: override
            )
          end

          next [] if value == false

          new(
            key,
            condition: value.nil? || value == true ? condition : value,
            override: override
          )
        }.flatten
      end

      # @api private
      def self.single_spec?(spec)
        reserved = %i[name source if when condition override key]
        return true if spec.key?(:name) || spec.key?(:source)

        return false if spec.key?(:eql) || spec.key?(:in) ||
          spec.key?(:included_in) || spec.key?(:match) || spec.key?(:not)

        spec.key?(:key) && (spec.keys - reserved).empty?
      end

      # Whether the alias is allowed to replace an explicitly provided canonical value
      #
      # @api private
      def overrides?
        [true, :always, :equal, :same, :empty, :blank].include?(override)
      end

      # Whether the alias may replace an explicit canonical value
      #
      # @api private
      def replaces_canonical_value?
        overrides?
      end

      # Whether the alias replaces only an empty canonical value
      #
      # @api private
      def replaces_empty_value?
        [true, :empty, :blank].include?(override)
      end

      # Whether the alias may replace a canonical value only when values are equal
      #
      # @api private
      def overrides_equal?
        override == :equal || override == :same
      end

      # @api private
      def inspect
        "#<#{self.class.name} name=#{name.inspect} override=#{override.inspect}>"
      end

      # Input keys to look up, in priority order
      #
      # @api private
      def candidates
        return EMPTY_ARRAY if name.nil?

        name.is_a?(::Symbol) ? [name, name.to_s] : [name, name.to_sym]
      end

      # All accepted input names for this alias
      #
      # @api private
      def accepted_names
        candidates
      end

      # Evaluate the alias against a source hash
      #
      # @return [Symbol, String, nil] The matched input key
      #
      # @api private
      def match(source, root: source, path: EMPTY_ARRAY)
        candidates = resolve_candidates(source, root: root, path: path)
        candidates.each do |candidate|
          return candidate if source.key?(candidate)
        end

        nil
      end

      # The value found in the source hash for this alias
      #
      # @api private
      def read(source, root: source, path: EMPTY_ARRAY)
        key = match(source, root: root, path: path)
        key.nil? ? nil : [key, source[key]]
      end

      # @api private
      def resolve_candidates(source, root:, path:)
        resolved = resolver ? resolver_candidates(source, root: root, path: path) : candidates

        return EMPTY_ARRAY unless condition_met?(source, root: root, path: path)

        resolved
      end

      # @api private
      def resolver_candidates(source, root:, path:)
        result = call_condition(resolver, source, root, path)

        return EMPTY_ARRAY if result.nil? || result == false

        self.class.cast(result).flat_map { |alias_item|
          alias_item.resolve_candidates(source, root: root, path: path)
        }.compact
      end

      # @api private
      def condition_met?(source, root:, path:)
        condition.nil? || condition == true || evaluate_condition(condition, source, root, path)
      end

      # @api private
      def evaluate_condition(condition, source, root, path)
        case condition
        when false
          false
        when nil, true
          true
        when ::Hash
          evaluate_hash_condition(condition, source, root, path)
        when ::Proc, ::Method
          !!call_condition(condition, source, root, path)
        else
          if condition.respond_to?(:call)
            !!call_condition(condition, source, root, path)
          else
            condition === source
          end
        end
      end

      # @api private
      def evaluate_hash_condition(condition, source, root, path)
        if (nested = condition[:if] || condition[:when] || condition[:condition])
          return evaluate_condition(nested, source, root, path)
        end

        if condition.key?(:key) || condition.key?(:name)
          target = source[condition[:key] || condition[:name]]

          return compare_condition(target, condition)
        end

        if condition.key?(:path)
          target = dig_condition(root, condition[:path])
          return compare_condition(target, condition)
        end

        if condition.key?(:eql)
          return source == condition[:eql]
        end

        compare_condition(source, condition)
      end

      # @api private
      def compare_condition(target, condition)
        if condition.key?(:eql)
          target == condition[:eql]
        elsif condition.key?(:in) || condition.key?(:included_in)
          values = condition[:in] || condition[:included_in]
          values.include?(target)
        elsif condition.key?(:match)
          matcher = condition[:match]
          matcher.respond_to?(:call) ? !!call_condition(matcher, target, target, EMPTY_ARRAY) : !!(matcher =~ target.to_s)
        elsif condition.key?(:not)
          target != condition[:not]
        elsif condition.key?(:if)
          true
        else
          true
        end
      end

      # @api private
      def dig_condition(root, path)
        keys = path.is_a?(::Array) ? path : [path]
        keys.reduce(root) { |value, key| value.is_a?(::Hash) ? value[key] : nil }
      end

      # @api private
      def call_condition(callable, source, root, path)
        case callable.arity
        when 0
          callable.call
        when 1
          callable.call(source)
        when 2
          callable.call(source, root)
        when 3
          callable.call(source, root, path)
        else
          callable.call(source, root, path)
        end
      end
    end
  end
end
