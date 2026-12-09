# frozen_string_literal: true

require_relative 'catalog'
require_relative 'packaging'
require_relative 'reception'

module PackagingArchive
  # Counts which packaging each printed spec name is actually used with across
  # raw receptions. Drives the "most-used packaging for the same spec name"
  # choice on a return line, without guessing from the catalog alone.
  class PackagingUsage
    def initialize
      @counts = Hash.new { |hash, key| hash[key] = Hash.new(0) }
    end

    def observe(reception)
      reception.records.each do |record|
        @counts[identity(record.site, record.spec)][record.unit] += 1
      end
      self
    end

    # Returns the most-used packaging unit for one spec at one site,
    # or nil when the spec has never been observed.
    def preferred(site, spec)
      observed = @counts[identity(site, spec)]
      return nil if observed.empty?

      observed.max_by { |unit, count| [count, unit == :case ? 1 : 0] }.first
    end

    # Resolves the most-used unit into a concrete Packaging. Case preferences
    # are pinned to the given edition so the chosen case size is unambiguous.
    def preferred_packaging(site, spec, catalog:, edition_id:)
      unit = preferred(site, spec)
      return nil if unit.nil?
      return Packaging.new(spec: spec, unit: :piece) if unit == :piece

      _, packaging, = catalog.resolve(site: site, spec: spec, on: nil, edition_id: edition_id)
      packaging
    end

    def counts_for(site, spec)
      @counts[identity(site, spec)].dup
    end

    private

    def identity(site, spec)
      [site, spec]
    end
  end
end
