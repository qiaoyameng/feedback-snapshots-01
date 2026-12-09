# frozen_string_literal: true

require_relative 'errors'
require_relative 'source'

module PackagingArchive
  # One physical return line. The material quantity in pieces is fixed by the
  # ticket and never changes; only the packaging/dock assignment is solved.
  # preferred_packaging is the packaging each line independently chose (for
  # example the most-used packaging for that spec name).
  class ReturnLine
    attr_reader :line_id, :site, :spec, :pieces, :preferred_packaging, :source

    def initialize(line_id:, site:, spec:, pieces:, preferred_packaging: nil, source: nil)
      @line_id = line_id
      @site = site
      @spec = spec
      @pieces = Integer(pieces)
      raise InvalidRecordError, 'return line pieces must be positive' if @pieces <= 0

      @preferred_packaging = preferred_packaging
      @source = source
      freeze
    end
  end

  # What one dock truly accepts during the cutover week: one catalog edition and
  # a signed case scope per [site, spec]. nil scope means unlimited whole cases;
  # loose pieces are always accepted.
  class Dock
    attr_reader :name, :edition_id, :scope

    def initialize(name:, edition_id:, scope: nil)
      @name = name.to_sym
      @edition_id = edition_id
      @scope = scope || {}
      freeze
    end

    def case_limit(site, spec)
      @scope[[site, spec]]
    end
  end

  class ReturnWorkOrder
    attr_reader :order_id, :lines, :old_dock, :new_dock

    def initialize(order_id:, lines:, old_dock:, new_dock:)
      @order_id = order_id
      @lines = lines.freeze
      @old_dock = old_dock
      @new_dock = new_dock
      freeze
    end

    def group_keys
      @lines.map { |line| [line.site, line.spec] }.uniq
    end

    def lines_for(site, spec)
      @lines.select { |line| line.site == site && line.spec == spec }
    end
  end
end
