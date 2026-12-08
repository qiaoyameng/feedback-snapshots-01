# frozen_string_literal: true

require "dry/schema/constants"

module Dry
  module Schema
    # Path represents a list of keys in a hash
    #
    # @api private
    class Path
      include ::Dry.Equalizer(:keys)
      include ::Comparable
      include ::Enumerable

      DIGIT_REGEX = /\A\d+\z/

      # @return [Array<Symbol>]
      attr_reader :keys

      alias_method :root, :first

      # Coerce a spec into a path object
      #
      # @param [Path, Symbol, String, Hash, Array<Symbol>] spec
      #
      # @return [Path]
      #
      # @api private
      def self.call(spec)
        case spec
        when ::Symbol
          new([spec])
        when ::Array
          new([*spec])
        when ::String
          new(parse_string(spec))
        when ::Hash
          new(keys_from_hash(spec))
        when self
          spec
        else
          raise ::ArgumentError, "+spec+ must be either a Symbol, Array, Hash or a #{name}"
        end
      end

      # Parse a dot/bracket notation string into path segments
      #
      # Numeric brackets become integer segments, so paths read from serialized
      # receipts (for example "box.0.weight" or "box[0].weight") resolve to the
      # same path as the in-memory representation `[:box, 0, :weight]`.
      #
      # @api private
      def self.parse_string(spec)
        spec.split(DOT).flat_map { |part|
          part.scan(/([^\[\]]+)|\[([^\]]*)\]/).filter_map { |name, index|
            if name
              DIGIT_REGEX.match?(name) ? Integer(name, 10) : name.to_sym
            elsif !index.empty?
              DIGIT_REGEX.match?(index) ? Integer(index, 10) : index.to_sym
            end
          }
        }
      end

      # Compare two path segments, treating strings and symbols with the same
      # name, and integer indexes and their string form, as equivalent.
      #
      # @api private
      def self.same_segment?(left, right)
        left == right || segment_name(left) == segment_name(right)
      end

      # @api private
      def self.segment_name(segment)
        case segment
        when ::Integer then segment.to_s
        when ::Symbol, ::String then segment.to_s
        else segment
        end
      end

      # @api private
      def self.[](spec)
        call(spec)
      end

      # Extract a list of keys from a hash
      #
      # @api private
      def self.keys_from_hash(hash)
        hash.inject([]) { |a, (k, v)|
          v.is_a?(::Hash) ? a.push(k, *keys_from_hash(v)) : a.push(k, v)
        }
      end

      # @api private
      def initialize(keys)
        @keys = keys
      end

      # @api private
      def to_h(value = EMPTY_ARRAY.dup)
        value = [value] unless value.is_a?(::Array)

        keys.reverse_each.reduce(value) { |result, key| {key => result} }
      end

      # @api private
      def each(&)
        keys.each(&)
      end

      # @api private
      def include?(other)
        other = self.class.call(other)

        return false if other.keys.length > keys.length

        keys[0, other.keys.length].zip(other.keys).all? { |left, right|
          self.class.same_segment?(left, right)
        }
      end

      # @api private
      def <=>(other)
        other = self.class.call(other)

        return keys.length <=> other.keys.length if include?(other) || other.include?(self)

        first_uncommon_index = (self & other).keys.length

        self.class.segment_name(keys[first_uncommon_index]) <=>
          self.class.segment_name(other.keys[first_uncommon_index])
      end

      # @api private
      def &(other)
        other = self.class.call(other)

        self.class.new(
          keys.take_while.with_index { |key, index|
            self.class.same_segment?(key, other.keys[index])
          }
        )
      end

      # @api private
      def last
        keys.last
      end

      # @api private
      def same_root?(other)
        root.equal?(other.root) || self.class.same_segment?(root, other.root)
      end

      EMPTY = new(EMPTY_ARRAY).freeze
    end
  end
end
