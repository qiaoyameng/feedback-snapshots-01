# frozen_string_literal: true

module Reconciliation
  # A column heading as it literally appears in a source CSV cell.
  #
  # The raw form is retained verbatim, including any surrounding quote
  # characters (a source cell may carry the quoted original title +"Qty"+).
  # The display form is a normalized presentation used for collision checks
  # and for the "same heading display" requirement.
  class Heading
    attr_reader :raw

    def initialize(raw)
      raise ArgumentError, "heading raw cannot be nil" if raw.nil?

      @raw = raw.dup.freeze
    end

    def display
      self.class.normalize(@raw)
    end

    def ==(other)
      other.is_a?(Heading) && other.raw == @raw
    end
    alias eql? ==

    def hash
      [self.class, @raw].hash
    end

    def to_s
      @raw
    end

    # Strip one pair of enclosing quotes, surrounding whitespace and case so
    # that +"Qty"+, +Qty+ and + qty + share one display identity. The raw
    # heading itself is never rewritten.
    def self.normalize(raw)
      text = raw.dup
      if text.length >= 2 && text.start_with?('"') && text.end_with?('"')
        text = text[1..-2]
      end
      text.strip.downcase
    end
  end
end
