# frozen_string_literal: true

require 'date'
require_relative 'catalog_edition'
require_relative 'errors'

module PackagingArchive
  # Immutable registry of catalog editions.
  #
  # Editions are appended, never rewritten: a correction publishes a new edition,
  # and every old issuance stays re-readable under its original packaging.
  class Catalog
    attr_reader :editions

    def initialize
      @editions = {}
      @order = []
    end

    def register_edition(edition)
      edition = edition.is_a?(CatalogEdition) ? edition : CatalogEdition.new(edition)
      if @editions.key?(edition.edition)
        raise DuplicatePackagingError, "edition #{edition.edition.inspect} is already registered"
      end
      @editions[edition.edition] = edition
      @order << edition.edition
      edition
    end

    def [](edition_id)
      @editions.fetch(edition_id) do
        raise UnknownVersionError, "unknown catalog edition #{edition_id.inspect}"
      end
    end

    # Latest edition in force on the given business date.
    def edition_for(date)
      day = date.is_a?(Date) ? date : Date.parse(date.to_s)
      candidates = @order.map { |id| @editions[id] }.select { |edition| edition.effective_on <= day }
      candidates.max_by(&:effective_on)
    end

    # A correction is a new, scoped edition. Only the [site, spec] keys it carries
    # are affected; every other key keeps resolving against earlier editions.
    def publish_correction(edition:, effective_on:, packagings:)
      register_edition(CatalogEdition.new(edition: edition, effective_on: effective_on, packagings: packagings))
    end

    # Resolves the packaging for a record, honoring the edition it was signed under.
    #
    # Returns a three-element array: [edition, packaging, resolution]
    # where resolution is :pinned, :effective, :legacy, or :pending_review.
    def resolve(site:, spec:, on: nil, edition_id: nil)
      if edition_id
        edition = self[edition_id]
        packaging = edition.packaging(site: site, spec: spec)
        return [edition, packaging, :pinned] if packaging
        return [edition, nil, :pending_review] if ambiguous?(site, spec)

        raise UnknownVersionError,
              "edition #{edition_id.inspect} has no packaging for spec #{spec.inspect} at site #{site.inspect}"
      end

      day = on || Date.today
      edition = edition_for(day)
      raise UnknownVersionError, "no catalog edition is in force on #{day}" if edition.nil?

      packaging = edition.packaging(site: site, spec: spec)
      return [edition, packaging, :effective] if packaging

      # Late-arriving goods or records carried by an older signed table:
      # fall back to the most recent edition that actually defined this spec.
      legacy = latest_edition_defining(site, spec)
      return [legacy, legacy.packaging(site: site, spec: spec), :legacy] if legacy

      raise UnknownVersionError,
            "no packaging known for spec #{spec.inspect} at site #{site.inspect}"
    end

    # True when the same printed spec name has been mapped to more than one
    # distinct packaging across editions at one site.
    def ambiguous?(site, spec)
      signatures(site, spec).uniq.size > 1
    end

    # All distinct packagings ever printed under one spec name at one site.
    def attributions(site, spec)
      @order.map { |id| @editions[id] }.map do |edition|
        entry = edition.packagings[[site, spec]]
        next unless entry

        { edition: edition.edition, effective_on: edition.effective_on, packaging: entry[:packaging] }
      end.compact
    end

    private

    def latest_edition_defining(site, spec)
      @order.map { |id| @editions[id] }.reverse.find do |edition|
        edition.packaging(site: site, spec: spec)
      end
    end

    def signatures(site, spec)
      attributions(site, spec).map { |entry| entry[:packaging].to_h }
    end
  end
end
