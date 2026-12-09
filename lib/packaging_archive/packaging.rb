# frozen_string_literal: true

module PackagingArchive
  # Immutable packaging definition: a named spec at one site, expressed either as
  # whole cases (`unit: :case`, `size:` pieces per case) or as loose pieces.
  class Packaging
    attr_reader :spec, :unit, :size

    def initialize(spec:, unit:, size: 1)
      raise InvalidRecordError, 'spec is required' if spec.nil? || spec.to_s.strip.empty?

      unit = unit.to_sym
      unless %i[case piece].include?(unit)
        raise InvalidRecordError, "unknown unit #{unit.inspect}"
      end

      size = Integer(size)
      if unit == :case && size <= 1
        raise InvalidRecordError, 'case packaging requires a size greater than 1'
      end
      if unit == :piece && size != 1
        raise InvalidRecordError, 'piece packaging must have size 1'
      end

      @spec = spec
      @unit = unit
      @size = size
      freeze
    end

    def case?
      @unit == :case
    end

    def piece?
      @unit == :piece
    end

    def pieces_for(quantity)
      Integer(quantity) * @size
    end

    def to_h
      { spec: @spec, unit: @unit, size: @size }
    end
  end
end
