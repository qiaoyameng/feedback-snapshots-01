# frozen_string_literal: true

class CSV
  module Archive
    # One field read from a scroll.
    #
    # +raw+ is the exact source bytes of the field, including its quotes.
    # +value+ is the typed value: a String for +:identifier+ and +:text+, an
    # Integer for +:integer+, or +nil+ for a blank unquoted field.
    class Field
      attr_reader :index
      attr_reader :name
      attr_reader :raw
      attr_reader :value
      attr_reader :type
      attr_reader :offset
      attr_reader :bytesize

      def initialize(index:, name:, raw:, value:, type:, offset:, bytesize:, quoted: false)
        @index = index
        @name = name
        @raw = raw
        @value = value
        @type = type
        @offset = offset
        @bytesize = bytesize
        @quoted = quoted
      end

      def quoted?
        @quoted
      end

      def blank?
        @value.nil?
      end

      def empty_string?
        @value.is_a?(String) and @value.empty?
      end

      def identifier?
        @type == :identifier
      end

      def integer?
        @type == :integer
      end

      def text?
        @type == :text
      end

      def byte_range
        @offset...(@offset + @bytesize)
      end

      alias_method :range, :byte_range

      def to_s
        @value.nil? ? "" : @value.to_s
      end

      def inspect
        "#<#{self.class} #{@name || @index}:#{@value.inspect} " \
          "(#{@type}#{@quoted ? ", quoted" : ""})>"
      end
    end
  end
end
