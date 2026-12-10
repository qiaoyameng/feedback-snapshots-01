# frozen_string_literal: true

class CSV
  class Ledger
    # An exact monetary amount. Values are kept as Rational numbers of
    # currency units; no binary floating point is used anywhere in Ledger.
    class Amount
      include Comparable

      attr_reader :value

      def self.parse(value)
        case value
        when Amount
          value
        when Integer
          new(Rational(value, 1))
        when Rational
          new(value)
        when String
          text = value.strip.delete(",")
          raise ArgumentError, "empty amount" if text.empty?

          new(Rational(text))
        else
          raise ArgumentError, "invalid amount: #{value.inspect}"
        end
      rescue ZeroDivisionError
        raise ArgumentError, "invalid amount: #{value.inspect}"
      end

      def self.zero
        @zero ||= new(Rational(0, 1))
      end

      def initialize(value)
        @value = Rational(value)
        freeze
      end

      def +(other)
        Amount.new(@value + Amount.parse(other).value)
      end

      def -(other)
        Amount.new(@value - Amount.parse(other).value)
      end

      def -@
        Amount.new(-@value)
      end

      def *(other)
        Amount.new(@value * other)
      end

      def abs
        Amount.new(@value.abs)
      end

      def zero?
        @value.zero?
      end

      def negative?
        @value.negative?
      end

      def positive?
        @value.positive?
      end

      def <=>(other)
        return nil unless other.is_a?(Amount)

        @value <=> other.value
      end

      def ==(other)
        other.is_a?(Amount) && @value == other.value
      end
      alias eql? ==

      def hash
        @value.hash
      end

      def to_r
        @value
      end

      def to_s
        cents = (@value * 100).round
        sign = cents.negative? ? "-" : ""
        whole, fraction = cents.abs.divmod(100)
        format("%s%d.%02d", sign, whole, fraction)
      end

      def inspect
        "#<#{self.class} #{to_s}>"
      end
    end
  end
end
