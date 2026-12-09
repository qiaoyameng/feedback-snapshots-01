# frozen_string_literal: true

module Dry
  module Schema
    module Inventory
      # Versioned carton specifications.
      #
      # A row is keyed by `[spec_id, sku]`. It lists the business dates it
      # covers and the date the row was reviewed. `business_dates == ["*"]`
      # denotes a baseline covering every date. Errata add newer rows covering
      # only the dates in the revision, so dates outside the erratum keep
      # resolving to the earlier full specification.
      #
      # @api private
      class SpecCatalog
        def initialize(rows = [])
          @rows = []
          rows.each { |row| upsert(row) }
        end

        def dup
          self.class.new(@rows.map(&:dup))
        end

        def to_a
          @rows.map(&:dup)
        end

        def upsert(row)
          normalized = hydrate(row)
          existing = @rows.find { |candidate|
            candidate.fetch("spec_id") == normalized.fetch("spec_id") &&
              candidate.fetch("sku") == normalized.fetch("sku")
          }
          if existing
            existing.replace(normalized)
          else
            @rows << normalized
          end
          self
        end

        # Latest reviewed row that covers the sku on the given date.
        def lookup_row(sku, business_date)
          date = Canon.date_string(business_date)
          eligible = @rows.select do |row|
            row.fetch("sku") == sku.to_s &&
              (row.fetch("business_dates").include?(Canon::WILDCARD) || row.fetch("business_dates").include?(date))
          end
          eligible.max_by { |row| [row.fetch("reviewed_at"), row.fetch("spec_id")] }
        end

        def lookup(sku, business_date)
          lookup_row(sku, business_date)&.fetch("kg_per_carton")
        end

        def basis(sku, business_date)
          row = lookup_row(sku, business_date)
          return nil unless row

          {
            "spec_id" => row.fetch("spec_id"),
            "reviewed_at" => row.fetch("reviewed_at"),
            "kg_per_carton" => row.fetch("kg_per_carton")
          }
        end

        private

        def hydrate(row)
          {
            "spec_id" => row.fetch("spec_id").to_s,
            "sku" => row.fetch("sku").to_s,
            "business_dates" => Array(row.fetch("business_dates")).map { |date|
              date.to_s == Canon::WILDCARD ? Canon::WILDCARD : Canon.date_string(date)
            }.uniq.sort,
            "reviewed_at" => Canon.date_string(row.fetch("reviewed_at")),
            "kg_per_carton" => Canon.decimal_string(row.fetch("kg_per_carton"))
          }
        end
      end
    end
  end
end
