# frozen_string_literal: true

module Dry
  module Schema
    # A key spec carrying source aliases for introspected or nested keys
    #
    # @api private
    class AliasedKey
      EMPTY = [].freeze

      # @return [Symbol, Array, Hash, Key] Wrapped key spec
      attr_reader :key

      # @return [Array<SourceAlias>] Source aliases for the key
      attr_reader :source_aliases

      # @api private
      def initialize(key, source_aliases, extra_fields: EMPTY)
        @key = key
        @source_aliases = source_aliases
        @extra_fields = extra_fields
      end

      # @return [Array<Symbol, String>] Authorized extra input keys
      attr_reader :extra_fields

      # Build a Key object from the wrapped spec
      #
      # @api private
      def to_key
        case key
        when Key
          key.new(source_aliases: source_aliases, extra_fields: extra_fields)
        when ::Hash
          root, rest = key.first
          Key::Hash[
            root,
            members: KeyMap.new(rest),
            source_aliases: source_aliases,
            extra_fields: extra_fields
          ]
        when ::Array
          root, rest = key
          Key::Array[
            root,
            member: KeyMap.new(rest),
            source_aliases: source_aliases,
            extra_fields: extra_fields
          ]
        else
          Key[key, source_aliases: source_aliases, extra_fields: extra_fields]
        end
      end

      # @api private
      def dump
        to_key.dump
      end
    end
  end
end
