# frozen_string_literal: true

module PackagingArchive
  # Where a fact came from: the raw reception or catalog edition that emitted it,
  # plus the physical line when it originated from a CSV reception.
  class Source
    attr_reader :origin, :edition, :line

    def initialize(origin:, edition: nil, line: nil)
      @origin = origin.to_s
      @edition = edition
      @line = line.nil? ? nil : Integer(line)
      freeze
    end

    def to_h
      hash = { origin: @origin }
      hash[:edition] = @edition unless @edition.nil?
      hash[:line] = @line unless @line.nil?
      hash
    end

    def ==(other)
      other.is_a?(Source) && other.to_h == to_h
    end
    alias eql? ==

    def hash
      to_h.hash
    end
  end
end
