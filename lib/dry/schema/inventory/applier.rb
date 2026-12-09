# frozen_string_literal: true

require "json"

module Dry
  module Schema
    module Inventory
      # Applies one canonical journal event to a {Projection}.
      #
      # Live intake, full replay and restart catch-up all use this applier, so
      # the three paths share one implementation of item state. Revisions whose
      # targets are not yet delivered are queued and retried after later events.
      #
      # @api private
      class Applier
        Result = Struct.new(:items, :evidence, :document, :spec_rows, keyword_init: true)

        def initialize(projection)
          @projection = projection
        end

        def apply_all(events)
          events.each { |event| apply(event) }
          drain_deferred
          self
        end

        # Retry revisions that were waiting for their target item. Repeats
        # until no further progress is made, then leaves the rest queued.
        def drain_deferred
          loop do
            pending = @projection.take_deferred
            break if pending.empty?

            ready, waiting = pending.partition { |event| resolvable?(event) }
            ready.each { |event| apply(event) }
            requeued = @projection.take_deferred
            waiting.each { |event| @projection.defer(event) }
            requeued.each { |event| @projection.defer(event) }
            break if ready.empty? && requeued.empty?
          end
          self
        end

        def resolvable?(event)
          targets = Array(event.fetch("revision", {})["targets"])
          return false if targets.empty?

          targets.any? { |target| @projection.item(target.fetch("item_id")) }
        end

        def apply(event)
          case event.fetch("kind")
          when "document" then apply_document(event)
          when "baseline" then apply_baseline(event)
          when Schemas::QUANTITY_CORRECTION then apply_quantity_correction(event)
          when Schemas::CARTON_SPEC_ERRATUM then apply_carton_spec_erratum(event)
          else
            raise Error, "unknown journal event kind #{event.fetch("kind").inspect}"
          end
        end

        private

        attr_reader :projection

        def apply_document(event)
          document = event.fetch("document")
          items = []
          evidence = []

          projection.add_spec_rows(event.fetch("spec_rows", []))
          document.fetch("items").each do |raw|
            item = build_item(document, raw, event)
            previous = projection.item(item.fetch("item_id"))
            projection.put_item(item)
            items << item
            evidence << diff(item, previous)
          end

          projection.register_document(document.fetch("document_id"), {
            "content_hash" => event.fetch("content_hash"),
            "event_id" => event.fetch("event_id"),
            "seq" => event.fetch("seq"),
            "form" => document.fetch("form"),
            "business_date" => document.fetch("business_date"),
            "item_ids" => document.fetch("items").map { |raw| raw.fetch("item_id") }
          })
          projection.advance(event.fetch("seq"))

          Result.new(items: items, evidence: evidence, document: document, spec_rows: [])
        end

        def apply_baseline(event)
          projection.add_spec_rows(event.fetch("rows"))
          projection.advance(event.fetch("seq"))
          Result.new(items: [], evidence: [], document: nil, spec_rows: event.fetch("rows"))
        end

        def apply_quantity_correction(event)
          revision = event.fetch("revision")
          items = []
          evidence = []

          revision.fetch("targets").each do |target|
            existing = projection.item(target.fetch("item_id"))
            unless existing
              # Queue the whole event; already-applied targets are skipped by
              # the revision-id check when it is retried.
              projection.defer(event)
              next
            end

            applied = Array(existing["corrections"]).any? { |row| row.fetch("revision_id") == revision.fetch("revision_id") }
            next if applied

            item = copy_item(existing)
            item["corrections"] << {
              "revision_id" => revision.fetch("revision_id"),
              "issued_at" => revision.fetch("issued_at"),
              "corrected_qty" => target.fetch("corrected_qty"),
              "direct" => target.fetch("direct") == true,
              "seq" => event.fetch("seq"),
              "event_id" => event.fetch("event_id")
            }

            item["previous"] = {
              "qty" => existing.fetch("current_qty"),
              "unit" => existing.fetch("current_unit"),
              "kg" => existing.fetch("current_kg")
            }
            if target.fetch("direct") == true
              item["direct_rewrite"] = true
              item["historical"] << {
                "qty" => existing.fetch("current_qty"),
                "unit" => existing.fetch("current_unit"),
                "mode" => existing.fetch("current_mode"),
                "kg" => existing.fetch("current_kg"),
                "spec" => existing.fetch("current_spec"),
                "reason" => "direct_correction",
                "revision_id" => revision.fetch("revision_id")
              }
            end
            item["current_qty"] = target.fetch("corrected_qty")
            # A target without a unit field means "keep the current unit"; an
            # explicitly blank unit clears it and leaves the item pending.
            unit = target.fetch("unit")
            item["current_unit"] = unit if unit.fetch("state") != "absent"
            item["current_mode"] = Canon.mode_for(item.fetch("form"), item.fetch("current_unit"))
            if item.fetch("current_mode")
              item["status"] = "confirmed"
              item["pending_reason"] = nil
            else
              item["status"] = "pending"
              item["pending_reason"] = "blank_unit"
            end
            item["current_spec"] = projection.catalog.basis(item.fetch("sku"), item.fetch("business_date"))
            item["current_kg"] = Canon.kg(item.fetch("current_qty"), item.fetch("current_mode"), item["current_spec"])

            projection.put_item(item)
            items << item
            evidence << diff(item, existing)
          end

          unless items.empty?
            projection.register_revision(revision.fetch("revision_id"), {
              "type" => revision.fetch("type"),
              "content_hash" => event.fetch("content_hash"),
              "event_id" => event.fetch("event_id"),
              "seq" => event.fetch("seq"),
              "issued_at" => revision.fetch("issued_at"),
              "targets" => revision.fetch("targets").map { |target| target.fetch("item_id") }
            })
          end
          projection.advance(event.fetch("seq"))

          Result.new(items: items, evidence: evidence, document: nil, spec_rows: [])
        end

        def apply_carton_spec_erratum(event)
          revision = event.fetch("revision")
          rows = revision.fetch("rows")
          affected = revision.fetch("affected_item_ids")

          projection.add_spec_rows(rows)
          items = []
          evidence = []

          affected.each do |item_id|
            existing = projection.item(item_id)
            next unless existing

            item = copy_item(existing)
            item["spec_history"].reject! { |row| row.fetch("revision_id") == revision.fetch("revision_id") }
            item["spec_history"] << {
              "revision_id" => revision.fetch("revision_id"),
              "spec_id" => revision.fetch("spec_id"),
              "previous" => existing.fetch("current_spec"),
              "kg_per_carton" => projection.catalog.lookup(item.fetch("sku"), item.fetch("business_date"))
            }
            item["current_spec"] = projection.catalog.basis(item.fetch("sku"), item.fetch("business_date"))
            item["current_kg"] = Canon.kg(item.fetch("current_qty"), item.fetch("current_mode"), item["current_spec"])
            if item.fetch("status") == "pending" && item.fetch("pending_reason") == "missing_carton_spec" && item.fetch("current_spec")
              item["status"] = "confirmed"
              item["pending_reason"] = nil
            end

            projection.put_item(item)
            items << item
            evidence << diff(item, existing)
          end

          projection.register_revision(revision.fetch("revision_id"), {
            "type" => revision.fetch("type"),
            "content_hash" => event.fetch("content_hash"),
            "event_id" => event.fetch("event_id"),
            "seq" => event.fetch("seq"),
            "issued_at" => revision.fetch("issued_at"),
            "spec_id" => revision.fetch("spec_id"),
            "effective_dates" => revision.fetch("effective_dates"),
            "affected_item_ids" => affected
          })
          projection.advance(event.fetch("seq"))

          Result.new(items: items, evidence: evidence, document: nil, spec_rows: rows)
        end

        # An item stores the evidence needed to explain later recomputation:
        # the quantity as first received, the form that supplied the default
        # unit, and the specification version applicable at intake.
        def build_item(document, raw, event)
          unit = raw.fetch("unit")
          basis = projection.catalog.basis(raw.fetch("sku"), document.fetch("business_date"))
          mode = Canon.mode_for(document.fetch("form"), unit)
          kg = Canon.kg(raw.fetch("qty"), mode, basis)
          status, reason =
            if mode.nil?
              ["pending", "blank_unit"]
            elsif mode == "carton" && basis.nil?
              ["pending", "missing_carton_spec"]
            else
              ["confirmed", nil]
            end

          {
            "item_id" => raw.fetch("item_id"),
            "document_id" => document.fetch("document_id"),
            "form" => document.fetch("form"),
            "business_date" => document.fetch("business_date"),
            "sku" => raw.fetch("sku"),
            "received_seq" => event.fetch("seq"),
            "received_event" => event.fetch("event_id"),
            "original" => {
              "qty" => raw.fetch("qty"),
              "unit" => unit,
              "mode" => mode,
              "spec" => basis,
              "kg" => kg
            },
            "current_qty" => raw.fetch("qty"),
            "current_unit" => unit,
            "current_mode" => mode,
            "current_kg" => kg,
            "current_spec" => basis,
            "status" => status,
            "pending_reason" => reason,
            "corrections" => [],
            "spec_history" => [],
            "historical" => [],
            "direct_rewrite" => false
          }
        end

        def copy_item(item)
          item.dup.tap do |copy|
            copy["corrections"] = Array(item["corrections"]).map(&:dup)
            copy["spec_history"] = Array(item["spec_history"]).map(&:dup)
            copy["historical"] = Array(item["historical"]).map(&:dup)
            copy["original"] = item.fetch("original").dup
          end
        end

        def diff(item, previous)
          {
            "item_id" => item.fetch("item_id"),
            "document_id" => item.fetch("document_id"),
            "business_date" => item.fetch("business_date"),
            "sku" => item.fetch("sku"),
            "form" => item.fetch("form"),
            "status" => item.fetch("status"),
            "original" => item.fetch("original").dup,
            "current" => {
              "qty" => item.fetch("current_qty"),
              "unit" => item.fetch("current_unit"),
              "mode" => item.fetch("current_mode"),
              "kg" => item.fetch("current_kg"),
              "spec" => item.fetch("current_spec")
            },
            "previous_kg" => previous&.fetch("current_kg"),
            "delta_kg" => Canon.delta(item.fetch("current_kg"), previous&.fetch("current_kg"))
          }
        end
      end
    end
  end
end
