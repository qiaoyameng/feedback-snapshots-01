# frozen_string_literal: true

require "json"

module Dry
  module Schema
    module Inventory
      # Turns validated inputs into canonical payloads.
      #
      # Both schema entry points produce the same canonical payload, including
      # the distinction between a missing unit and an explicitly blank one.
      #
      # @api private
      class Normalizer
        class << self

        def document(result)
          data = result.to_h
          document_id = Canon.string(data.fetch(:document_id))
          form = Canon.string(data.fetch(:form))
          business_date = Canon.date_string(data.fetch(:business_date))

          items = data.fetch(:items).map { |raw| item(raw, document_id) }.sort_by { |raw| raw.fetch("item_id") }
          duplicate = items.map { |raw| raw.fetch("item_id") }.tally.find { |_, count| count > 1 }
          if duplicate
            raise InvalidDocument.new(document_id, {items: ["duplicate item_id #{duplicate.first.inspect}"]})
          end

          canonical = {
            "document_id" => document_id,
            "form" => form,
            "business_date" => business_date,
            "items" => items
          }
          {payload: canonical, content_hash: Canon.digest(canonical)}
        end

        def baseline(result)
          data = result.to_h
          rows = data.fetch(:entries).map { |raw|
            {
              "spec_id" => Canon.string(data.fetch(:spec_id)),
              "sku" => Canon.string(raw.fetch(:sku)),
              "business_dates" => [Canon::WILDCARD],
              "reviewed_at" => Canon.date_string(data.fetch(:reviewed_at)),
              "kg_per_carton" => Canon.decimal_string(raw.fetch(:kg_per_carton))
            }
          }.sort_by { |row| row.fetch("sku") }

          {payload: {"rows" => rows}, content_hash: Canon.digest(rows)}
        end

        def revision(result)
          data = result.to_h
          revision_id = Canon.string(data.fetch(:revision_id))
          type = Canon.string(data.fetch(:type))
          issued_at = Canon.date_string(data.fetch(:issued_at))

          canonical =
            case type
            when Schemas::QUANTITY_CORRECTION
              {
                "revision_id" => revision_id,
                "type" => type,
                "issued_at" => issued_at,
                "targets" => data.fetch(:targets).map { |raw| target(raw, revision_id) }
                  .sort_by { |raw| raw.fetch("item_id") }
              }
            when Schemas::CARTON_SPEC_ERRATUM
              {
                "revision_id" => revision_id,
                "type" => type,
                "issued_at" => issued_at,
                "spec_id" => Canon.string(data.fetch(:spec_id)),
                "effective_dates" => data.fetch(:effective_dates).map { |raw| Canon.date_string(raw) }.uniq.sort,
                "entries" => data.fetch(:entries).map { |raw|
                  {
                    "sku" => Canon.string(raw.fetch(:sku)),
                    "kg_per_carton" => Canon.decimal_string(raw.fetch(:kg_per_carton))
                  }
                }.sort_by { |raw| raw.fetch("sku") }
              }
            else
              raise UnknownRevisionType.new(revision_id, type)
            end

          {payload: canonical, content_hash: Canon.digest(canonical)}
        end

        def item(raw, document_id)
          unit = Canon.unit_of(raw)
          reject_invalid_unit(unit, document_id, raw.fetch(:item_id), "document")
          {
            "item_id" => Canon.string(raw.fetch(:item_id)),
            "sku" => Canon.string(raw.fetch(:sku)),
            "qty" => Canon.decimal_string(raw.fetch(:qty)),
            "unit" => unit
          }
        end

        def target(raw, revision_id)
          unit = Canon.unit_of(raw)
          reject_invalid_unit(unit, revision_id, raw.fetch(:item_id), "revision")
          {
            "item_id" => Canon.string(raw.fetch(:item_id)),
            "corrected_qty" => Canon.decimal_string(raw.fetch(:corrected_qty)),
            "unit" => unit,
            "direct" => raw.fetch(:direct, false) == true
          }
        end

        def reject_invalid_unit(unit, id, item_id, kind)
          return unless unit.fetch("state") == "invalid"

          raise InvalidDocument.new(id, {"#{item_id}.unit" => ["must be kg, carton, or blank"]}, kind: kind)
        end
        end
      end
    end
  end
end
