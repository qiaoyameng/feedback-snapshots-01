# frozen_string_literal: true

require "bigdecimal"

module Dry
  module Schema
    module Inventory
      # Read-only collection of item rows.
      class InventoryView
        include Enumerable

        def initialize(rows)
          @rows = rows
        end

        def each(&)
          @rows.each(&)
        end

        def to_a
          @rows
        end

        def item_ids
          @rows.map(&:item_id)
        end

        def totals
          confirmed = @rows.select { |row| row.status == "confirmed" }
          {
            "kg" => Canon.decimal_string(confirmed.sum { |row| Canon.decimal(row.kg || 0) }),
            "qty" => Canon.decimal_string(confirmed.sum { |row| Canon.decimal(row.qty || 0) }),
            "confirmed_items" => confirmed.length,
            "pending_items" => @rows.length - confirmed.length
          }
        end
      end

      # One item's live state plus its evidence trail.
      class ItemView
        attr_reader :item

        def initialize(item)
          @item = item
        end

        def item_id = item.fetch("item_id")
        def document_id = item.fetch("document_id")
        def business_date = item.fetch("business_date")
        def sku = item.fetch("sku")
        def form = item.fetch("form")
        def status = item.fetch("status")
        def qty = item.fetch("current_qty")
        def mode = item.fetch("current_mode")
        def kg = item.fetch("current_kg")
        def spec = item.fetch("current_spec")
        def original_qty = item.fetch("original").fetch("qty")
        def original_kg = item.fetch("original").fetch("kg")

        def to_h
          {
            "item_id" => item_id,
            "document_id" => document_id,
            "business_date" => business_date,
            "sku" => sku,
            "form" => form,
            "status" => status,
            "qty" => qty,
            "mode" => mode,
            "kg" => kg,
            "spec" => spec
          }
        end

        def audit
          ItemAudit.new(item)
        end
      end

      # Explains every stored amount: original quantity, original form, and the
      # specification version that applied when the item was received.
      class ItemAudit
        attr_reader :item

        def initialize(item)
          @item = item
        end

        def original
          {
            "qty" => item.fetch("original").fetch("qty"),
            "unit" => item.fetch("original").fetch("unit"),
            "mode" => item.fetch("original").fetch("mode"),
            "kg" => item.fetch("original").fetch("kg"),
            "form" => item.fetch("form"),
            "business_date" => item.fetch("business_date"),
            "spec" => item.fetch("original").fetch("spec"),
            "document_id" => item.fetch("document_id"),
            "event" => item.fetch("received_event"),
            "seq" => item.fetch("received_seq")
          }
        end

        def current
          {
            "qty" => item.fetch("current_qty"),
            "unit" => item.fetch("current_unit"),
            "mode" => item.fetch("current_mode"),
            "kg" => item.fetch("current_kg"),
            "spec" => item.fetch("current_spec"),
            "status" => item.fetch("status"),
            "pending_reason" => item.fetch("pending_reason")
          }
        end

        def corrections = item.fetch("corrections").map(&:dup)
        def spec_history = item.fetch("spec_history").map(&:dup)
        def historical = item.fetch("historical", []).map(&:dup)
        def direct_rewrite? = item.fetch("direct_rewrite", false)

        def delta_kg
          Canon.delta(item.fetch("current_kg"), item.fetch("original").fetch("kg"))
        end

        def to_h
          {
            "item_id" => item.fetch("item_id"),
            "original" => original,
            "current" => current,
            "delta_kg" => delta_kg,
            "corrections" => corrections,
            "spec_history" => spec_history,
            "historical" => historical,
            "direct_rewrite" => direct_rewrite?
          }
        end
      end

      PublishedReport = Struct.new(:business_date, :manifest, :report) do
        def report_hash = manifest.fetch("report_hash")
        def rows = report.fetch("items")
      end
    end
  end
end
