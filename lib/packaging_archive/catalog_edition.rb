# frozen_string_literal: true

require 'date'

module PackagingArchive
  # One frozen catalog edition. Editions are never mutated in place: a correction
  # publishes a new edition, so an old issuance can always be re-read under the
  # packaging rules that were signed at the time.
  class CatalogEdition
    attr_reader :edition, :effective_on, :packagings

    def initialize(edition:, effective_on:, packagings:)
      @edition = edition
      @effective_on = parse_date(effective_on)
      @packagings = {}
      packagings.each { |entry| add_packaging(entry) }
      @packagings.freeze
      freeze
    end

    # Keyed by [site, spec]; the same printed spec can legitimately mean
    # different pack sizes at different sites (A: 24/case vs B: 16/case).
    def packaging(site:, spec:)
      entry = entry_for(site, spec)
      entry && entry[:packaging]
    end

    def entry_for(site, spec)
      @packagings[key(site, spec)]
    end

    def specs_for(site)
      @packagings.values.select { |entry| entry[:site] == site }.map { |entry| entry[:spec] }.uniq
    end

    def affected_keys
      @packagings.keys
    end

    private

    def add_packaging(entry)
      site = entry.fetch(:site)
      spec = entry.fetch(:spec)
      packaging = entry[:packaging].is_a?(Packaging) ? entry[:packaging] : Packaging.new(entry)
      map_key = key(site, spec)
      if @packagings.key?(map_key)
        raise DuplicatePackagingError,
              "spec #{spec.inspect} at site #{site.inspect} is declared twice in edition #{@edition.inspect}"
      end
      @packagings[map_key] = { site: site, spec: spec, packaging: packaging, source: entry[:source] }
    end

    def key(site, spec)
      [site, spec]
    end

    def parse_date(value)
      return value if value.is_a?(Date)

      Date.parse(value.to_s)
    end
  end
end
