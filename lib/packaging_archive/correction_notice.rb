# frozen_string_literal: true

require 'date'
require_relative 'catalog'

module PackagingArchive
  # One physical line whose packaging actually changes because of a correction.
  class AffectedLine
    attr_reader :record, :origin, :line, :from_packaging, :to_packaging

    def initialize(record:, from_packaging:, to_packaging:)
      @record = record
      @origin = record.source.origin
      @line = record.source.line
      @from_packaging = from_packaging
      @to_packaging = to_packaging
      freeze
    end
  end

  # The blast radius of a catalog correction.
  #
  # Only products, source batches and physical lines whose packaging truly
  # changes are notified. Lines signed under an older edition are preserved and
  # listed separately rather than rewritten, and another site keeps shipping
  # independently because it is not among the corrected keys.
  class CorrectionNotice
    attr_reader :edition, :effective_on, :corrected_keys

    def initialize(catalog)
      @catalog = catalog
    end

    def analyze(correction_edition, receptions)
      @edition = correction_edition.edition
      @effective_on = correction_edition.effective_on
      @corrected_keys = correction_edition.affected_keys
      previous = @catalog.edition_for(@effective_on - 1)

      affected = []
      preserved = []
      review = []
      all_sites = []
      Array(receptions).each do |reception|
        reception.records.each do |record|
          all_sites << record.site
          next unless @corrected_keys.include?([record.site, record.spec])

          if record.signed_edition
            preserved << record
            next
          end

          # Rows received before the correction's business day stay on prior rules.
          next if Date.parse(record.business_date.to_s) < @effective_on

          from_packaging = previous && previous.packaging(site: record.site, spec: record.spec)
          to_packaging = correction_edition.packaging(site: record.site, spec: record.spec)

          if to_packaging.nil? || (from_packaging && from_packaging.to_h == to_packaging.to_h)
            # Same-name specs that lost their unique attribution, or specs in the
            # corrected batch whose packaging did not change, stay open for review.
            review << record
            next
          end

          affected << AffectedLine.new(record: record, from_packaging: from_packaging,
                                       to_packaging: to_packaging)
        end
      end

      Result.new(
        edition: @edition,
        effective_on: @effective_on,
        corrected_keys: @corrected_keys,
        affected_lines: affected,
        preserved_records: preserved,
        review_records: review,
        unaffected_sites: all_sites.uniq - affected.map { |line| line.record.site }.uniq
      )
    end

    # Structured result returned by CorrectionNotice#analyze.
    class Result
      attr_reader :edition, :effective_on, :corrected_keys, :affected_lines,
                  :preserved_records, :review_records, :unaffected_sites

      def initialize(edition:, effective_on:, corrected_keys:, affected_lines:,
                     preserved_records:, review_records:, unaffected_sites:)
        @edition = edition
        @effective_on = effective_on
        @corrected_keys = corrected_keys
        @affected_lines = affected_lines
        @preserved_records = preserved_records
        @review_records = review_records
        @unaffected_sites = unaffected_sites
        freeze
      end

      def affected_products
        @affected_lines.map { |line| [line.record.site, line.record.spec] }.uniq
      end

      # source batch origin => physical line numbers
      def affected_sources
        @affected_lines.group_by(&:origin).transform_values { |lines| lines.map(&:line).sort }
      end
    end
  end
end
