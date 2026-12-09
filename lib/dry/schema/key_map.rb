# frozen_string_literal: true

require "dry/schema/constants"

module Dry
  module Schema
    # Represents a list of keys defined by the DSL
    #
    # KeyMap objects expose an API for introspecting schema keys and the ability
    # to rebuild an input hash using configured coercer function.
    #
    # Instances of this class are used as the very first step by the schema processors.
    #
    # @api public
    class KeyMap
      extend ::Dry::Core::Cache

      include ::Dry.Equalizer(:keys)
      include ::Enumerable

      # @return [Array<Key>] A list of defined key objects
      attr_reader :keys

      # Coerce a list of key specs into a key map
      #
      # @example
      #   KeyMap[:id, :name]
      #   KeyMap[:title, :artist, tags: [:name]]
      #   KeyMap[:title, :artist, [:tags]]
      #
      # @return [KeyMap]
      #
      # @api public
      def self.[](*keys)
        new(keys)
      end

      # Build new, or returned a cached instance of a key map
      #
      # @param [Array<Symbol>, Array, Hash<Symbol=>Array>] args
      #
      # @return [KeyMap]
      def self.new(*args)
        return super if args.any? { |arg| arg.is_a?(AliasedKey) }

        fetch_or_store(*args) { super }
      end

      # Set key objects
      #
      # @api private
      def initialize(keys)
        @keys = keys.map { |key| build_key(key) }
        @extras = extras_from(keys)
      end

      # Extra input names authorized by keys in this map
      #
      # Extras belong to the containing item, so they are registered on the
      # map that owns the key declaring them.
      #
      # @api private
      def extras_from(keys)
        extras = EMPTY_ARRAY

        keys.each do |key|
          candidates = key.is_a?(::Hash) ? key.values : [key]

          candidates.each do |candidate|
            if candidate.is_a?(AliasedKey)
              extras = [*extras, *candidate.extra_fields]
            elsif candidate.is_a?(Key)
              extra_names = candidate.respond_to?(:extra_fields) ? candidate.extra_fields : EMPTY_ARRAY
              extras = [*extras, *extra_names]
            end
          end
        end

        extras = extras.compact.uniq
        extras.empty? ? nil : extras
      end

      # @api private
      def build_nested_map(spec)
        KeyMap.new(spec)
      end

      # @api private
      def build_key(key)
        case key
        when Key
          key
        when AliasedKey
          key.to_key
        when ::Hash
          root, rest = key.first
          Key::Hash[root, members: build_nested_map(rest)]
        when ::Array
          root, rest = key
          Key::Array[root, member: build_nested_map(rest)]
        else
          Key[key]
        end
      end

      # Write a new hash based on the source hash
      #
      # @param [Hash] source The source hash
      # @param [Hash] target The target hash
      # @param [Hash, nil] origins Optional map of canonical paths to source paths
      #
      # @return [Hash]
      #
      # @api public
      def write(source = EMPTY_HASH, target = EMPTY_HASH.dup, origins = nil, root = nil, path = EMPTY_ARRAY)
        root ||= source
        keys.each { |key| key.write(source, target, origins, root, path) }
        write_extras(source, target)
        target
      end

      # @api private
      def write_with(source, target, origins, root, path)
        keys.each { |key| key.write_with(source, target, origins, root, path) }
        write_extras(source, target)
        target
      end

      # Copy extras authorized by any key in this map
      #
      # @api private
      def write_extras(source, target)
        return target unless source.is_a?(::Hash)
        return target unless @extras

        @extras.each do |extra|
          if source.key?(extra)
            target[extra] = source[extra]
          elsif source.key?(extra.to_s)
            target[extra] = source[extra.to_s]
          end
        end
        target
      end

      # Input names accepted by the keys in this map, including extras
      #
      # @api private
      def accepted_extras
        @extras || EMPTY_ARRAY
      end

      # Return a new key map that is configured to coerce keys using provided coercer function
      #
      # @return [KeyMap]
      #
      # @api public
      def coercible(&coercer)
        self.class.new(map { |key| key.coercible(&coercer) })
      end

      # Return a new key map with stringified keys
      #
      # A stringified key map is suitable for reading hashes with string keys
      #
      # @return [KeyMap]
      #
      # @api public
      def stringified
        self.class.new(map(&:stringified))
      end

      # @api private
      def to_dot_notation
        @to_dot_notation ||= map(&:to_dot_notation).flatten
      end

      # Return accepted input path notation, including source aliases
      #
      # @api private
      def to_accepted_dot_notation
        @to_accepted_dot_notation ||= map(&:to_accepted_dot_notation).flatten
      end

      # Whether any key in this map (including nested maps) carries aliases
      #
      # @api private
      def aliased?
        return @aliased unless @aliased.nil?

        @aliased = keys.any? { |key| aliased_key?(key) }
      end

      # @api private
      def aliased_key?(key)
        return true if key.aliased?

        if key.respond_to?(:members)
          key.members.aliased?
        elsif key.respond_to?(:member)
          key.member.respond_to?(:aliased?) && key.member.aliased?
        else
          false
        end
      end

      # Fast-path flag for maps without aliases or authorized extras
      #
      # @api private
      def plain_tree?
        @plain_tree = !aliased? if @plain_tree.nil?
        @plain_tree
      end

      # Iterate over keys
      #
      # @api public
      def each(&)
        keys.each(&)
      end

      # Return a new key map merged with the provided one
      #
      # @param [KeyMap, Array] other Either a key map or an array with key specs
      #
      # @return [KeyMap]
      def +(other)
        self.class.new(keys + other.to_a)
      end

      # Return a string representation of a key map
      #
      # @return [String]
      def inspect
        "#<#{self.class}[#{keys.map(&:dump).map(&:inspect).join(", ")}]>"
      end

      # Dump keys to their spec format
      #
      # @return [Array]
      def dump
        keys.map(&:dump)
      end
    end
  end
end
