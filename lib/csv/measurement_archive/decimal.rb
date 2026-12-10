# frozen_string_literal: true

class CSV
  class MeasurementArchive
    # An exact decimal value with an explicit declared number of places.
    #
    # Values are held as Rational, so normalisation, comparison, totals, and
    # unit conversion never pass through binary floating point.
    class Decimal
      PATTERN = /\A([+-]?)(\d+)(?:([.,])(\d+))?\z/.freeze

      attr_reader :text, :mark, :places, :numerator, :denominator

      # Returns nil when +text+ is not a decimal in the declared lexicon.
      #
      # +places+ is the station's declared scale. When it is nil, the literal
      # scale is kept but the caller can record that no scale was declared.
      def self.parse(text, mark:, places:)
        return nil if text.nil?
        match = PATTERN.match(text)
        return nil unless match
        literal_mark = match[3]
        return nil if literal_mark && literal_mark != mark

        sign = match[1] == "-" ? -1 : 1
        whole = match[2]
        fraction = match[4] || ""
        literal_places = fraction.length

        if places.nil?
          places = literal_places
        elsif places.is_a?(Integer) && places >= 0
          return nil if literal_places > places
          fraction = fraction.ljust(places, "0")
        else
          return nil
        end

        scale = 10**places
        integer = whole.to_i * scale
        integer += fraction.to_i unless fraction.empty?
        value = Rational(sign * integer, scale)
        new(text: text, mark: mark, places: places, value: value)
      end

      # Renders +value+ at exactly +places+ places. Raises when the value
      # cannot be represented exactly at that scale.
      def self.format_rational(value, places, mark: ".")
        value = Rational(value)
        unless places.is_a?(Integer) && places >= 0
          raise ArchiveError, "no declared scale for #{value}"
        end

        sign = value.negative? ? "-" : ""
        value = value.abs
        scale = 10**places
        scaled = value * scale
        unless scaled.denominator == 1
          raise ArchiveError, "cannot represent #{value} at #{places} places"
        end

        integer = scaled.numerator
        text =
          if places.zero?
            integer.to_s
          else
            whole, fraction = integer.divmod(scale)
            "#{whole}.#{fraction.to_s.rjust(places, '0')}"
          end
        text = "#{sign}#{text}"
        mark == "." ? text : text.tr(".", mark)
      end

      # Returns true when +value+ has an exact rendering at +places+.
      def self.exact?(value, places)
        return false unless places.is_a?(Integer) && places >= 0
        (Rational(value) * (10**places)).denominator == 1
      end

      # Renders a Rational exactly, trimming trailing zeros, without using
      # a fixed declared scale. Raises when the value has no finite decimal
      # representation.
      def self.format_exact(value)
        value = Rational(value)
        return "0" if value.zero?

        sign = value.negative? ? "-" : ""
        value = value.abs
        denominator = value.denominator
        twos = 0
        fives = 0
        while (denominator % 2).zero?
          denominator /= 2
          twos += 1
        end
        while (denominator % 5).zero?
          denominator /= 5
          fives += 1
        end
        unless denominator == 1
          raise ArchiveError, "#{value} has no finite decimal representation"
        end

        places = [twos, fives].max
        scaled = value * (10**places)
        integer = scaled.numerator
        text =
          if places.zero?
            integer.to_s
          else
            whole, fraction = integer.divmod(10**places)
            fraction_text = fraction.to_s.rjust(places, "0").sub(/0+\z/, "")
            fraction_text.empty? ? whole.to_s : "#{whole}.#{fraction_text}"
          end
        "#{sign}#{text}"
      end

      def initialize(text:, mark:, places:, value:)
        @text = text
        @mark = mark
        @places = places
        @numerator = value.numerator
        @denominator = value.denominator
      end

      def value
        Rational(@numerator, @denominator)
      end

      alias to_r value

      def ==(other)
        other.is_a?(Decimal) && value == other.value
      end

      def eql?(other)
        self == other
      end

      def hash
        value.hash
      end

      def <=>(other)
        value <=> other.value
      end

      def zero?
        value.zero?
      end

      def canonical
        self.class.format_rational(value, places, mark: ".")
      end

      def rendered(mark: @mark)
        self.class.format_rational(value, places, mark: mark)
      end

      def to_s
        text
      end
    end
  end
end
