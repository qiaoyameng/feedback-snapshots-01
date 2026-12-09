# frozen_string_literal: true

require "fileutils"
require "json"

module Dry
  module Schema
    module Inventory
      # Inventory import engine.
      #
      # Durable layout:
      #
      #   journal/events.ndjson   canonical, append-only event log
      #   state/cursor.json       committed journal offset and event sequence
      #   state/items/            one atomically replaced JSON file per item
      #   state/seen/             delivery and revision deduplication markers
      #   index/dates/            item ids per business date
      #   specs/catalog.json      carton specification cache
      #   reports/<date>/         immutable published daily reports
      #
      # Intake and revisions append an event, update only the item files the
      # event touches, and then commit the cursor. `replay` re-applies the log
      # through the same {Applier}; `restart` applies only events past the
      # cursor. That keeps routine correction work proportional to the number
      # of changed items rather than the size of history.
      #
      # @api public
      class Engine
        JOURNAL = "journal/events.ndjson"
        CURSOR = "state/cursor.json"
        SPECS = "specs/catalog.json"
        PENDING_REVISIONS = "state/pending_revisions.ndjson"
        REPORTS = "reports"
        MANIFEST = "manifest.json"

        attr_reader :store, :via

        def initialize(root, fault: nil, via: :params, clock: nil)
          @store = Store.new(root, fault: fault)
          @via = via
          @clock = clock
          @item_offsets = nil
        end

        def via=(entry)
          assert_via!(entry)
          @via = entry
        end

        def fault=(callable)
          @store.fault = callable
        end

        # ---------------------------------------------------------------- specs

        def open_baseline(raw = nil, via: @via, **fields)
          assert_via!(via)
          raw = payload(raw, fields)
          result = Schemas.baseline(via).call(stringify(raw))
          raise InvalidBaselineSpec.new(result.errors.to_h) unless result.success?

          canonical = Normalizer.baseline(result)
          rows = canonical.fetch(:payload).fetch("rows")
          seen_id = rows.map { |row| row.fetch("spec_id") }.uniq.join(",")
          seen = @store.read_json(@store.seen_path("baseline", seen_id), kind: :seen)
          if seen
            return Outcome.new(status: :duplicate, replay: true) if seen.fetch("content_hash") == canonical.fetch(:content_hash)

            raise ConflictingDelivery.new("baseline", seen_id)
          end

          event = {
            "kind" => "baseline",
            "event_id" => "baseline:#{next_seq}",
            "seq" => next_seq,
            "content_hash" => canonical.fetch(:content_hash),
            "rows" => rows
          }
          committed = append(event)
          catalog = load_catalog
          rows.each { |row| catalog.upsert(row) }
          write_seen("baseline", seen_id, canonical.fetch(:content_hash), committed)
          persist_specs(catalog)
          commit_cursor(event.fetch("seq"))
          Outcome.new(status: :accepted, item_ids: [])
        end

        # ----------------------------------------------------------------- intake

        def deliver(raw = nil, via: @via, **fields)
          assert_via!(via)
          raw = payload(raw, fields)
          canonical = ingest_document(raw, via)
          document = canonical.fetch(:payload)
          document_id = document.fetch("document_id")
          digest = canonical.fetch(:content_hash)
          seen = @store.read_json(@store.seen_path("document", document_id), kind: :seen)
          if seen
            # Redelivering already accepted content is always harmless, even
            # after its date was published; only new content is gated.
            return Outcome.new(status: :duplicate, document_id: document_id, replay: true) if seen.fetch("content_hash") == digest

            raise ConflictingDelivery.new("document", document_id)
          end

          if published?(document.fetch("business_date"))
            raise PublishedPeriodLocked.new(document_id, [document.fetch("business_date")])
          end

          event = {
            "kind" => "document",
            "event_id" => "document:#{document_id}",
            "seq" => next_seq,
            "content_hash" => digest,
            "document" => document
          }
          committed = append(event)
          @store.inject("deliver:after-journal", {"document_id" => document_id})
          catalog = load_catalog
          prior_by_id = load_items_map(document.fetch("items").map { |raw| raw.fetch("item_id") })
          projection = Projection.from_items(prior_by_id, catalog)
          applier = Applier.new(projection)
          result = applier.apply(event)

          # Quantity corrections can arrive before the document they target.
          # Those events were queued in the journal; replay them now that the
          # target exists, and persist their items alongside this delivery.
          earlier = pending_revision_events(result.items.map { |item| item.fetch("item_id") })
          earlier.each { |revision_event| applier.apply(revision_event) }
          applier.drain_deferred

          changed_ids = (result.items.map { |item| item.fetch("item_id") } + earlier_targets(earlier)).uniq
          write_seen("document", document_id, digest, committed)
          persist_items(changed_ids.filter_map { |id| (item = projection.item(id)) && ItemView.new(item) }, catalog)
          commit_cursor(event.fetch("seq"))
          Outcome.new(status: :accepted, document_id: document_id, item_ids: result.items.map { |item| item.fetch("item_id") }, event: committed)
        end

        def revise(raw = nil, via: @via, **fields)
          assert_via!(via)
          raw = payload(raw, fields)
          canonical = ingest_revision(raw, via)
          revision = canonical.fetch(:payload)
          revision_id = revision.fetch("revision_id")
          digest = canonical.fetch(:content_hash)
          seen = @store.read_json(@store.seen_path("revision", revision_id), kind: :seen)
          if seen
            return Outcome.new(status: :duplicate, revision_id: revision_id, replay: true) if seen.fetch("content_hash") == digest

            raise ConflictingDelivery.new("revision", revision_id)
          end

          catalog = load_catalog
          projection =
            if revision.fetch("type") == Schemas::QUANTITY_CORRECTION
              Projection.from_items(load_items_map(revision.fetch("targets").map { |raw| raw.fetch("item_id") }), catalog)
            else
              projection_for_erratum(revision, catalog)
            end
          event = revision_event(revision, digest, projection)
          committed = append(event)
          @store.inject("revise:after-journal", {"revision_id" => revision_id})
          result = Applier.new(projection).apply(event)
          write_seen("revision", revision_id, digest, committed)
          write_pending_revisions(pending_revisions + [event]) if result.items.empty? && revision.fetch("type") == Schemas::QUANTITY_CORRECTION
          persist_items(result.items, projection.catalog)
          persist_specs(projection.catalog)
          commit_cursor(event.fetch("seq"))
          Outcome.new(status: :accepted, revision_id: revision_id, item_ids: result.items.map { |item| item.fetch("item_id") }, event: committed)
        end

        # --------------------------------------------------------------- read side

        def inventory(business_date: nil, sku: nil, status: nil, document_id: nil)
          rows =
            if business_date
              load_items_by_id(@store.read_ids(@store.date_index(Canon.date_string(business_date)), kind: :index))
            else
              @store.load_items.map { |item| ItemView.new(item) }
            end
          rows = rows.select { |view| view.sku == sku.to_s } if sku
          rows = rows.select { |view| view.status == status.to_s } if status
          rows = rows.select { |view| view.document_id == document_id.to_s } if document_id
          InventoryView.new(rows.sort_by { |view| [view.business_date, view.document_id, view.item_id] })
        end

        def item(item_id)
          raw = read_item(item_id.to_s)
          raw && ItemView.new(raw)
        end

        def audit_item(item_id)
          view = item(item_id)
          raise UnknownItem.new(item_id) unless view

          view.audit
        end

        def differences
          @store.load_items.map { |item| ItemView.new(item) }.select { |view| view.status == "confirmed" }
            .filter_map do |view|
              original_kg = view.original_kg
              next if original_kg.nil? || view.kg.nil?

              delta = Canon.delta(view.kg, original_kg)
              next if delta == "0"

              {
                "item_id" => view.item_id,
                "document_id" => view.document_id,
                "business_date" => view.business_date,
                "sku" => view.sku,
                "original_qty" => view.original_qty,
                "original_form" => view.form,
                "original_spec" => view.item.fetch("original").fetch("spec"),
                "original_kg" => original_kg,
                "current_qty" => view.qty,
                "current_spec" => view.spec,
                "current_kg" => view.kg,
                "delta_kg" => delta,
                "quantity_revisions" => view.item.fetch("corrections").map { |row| row.fetch("revision_id") },
                "spec_revisions" => view.item.fetch("spec_history").map { |row| row.fetch("revision_id") }
              }
            end
            .sort_by { |row| row.fetch("item_id") }
        end

        def totals(items = nil)
          items ||= @store.load_items
          confirmed = items.select { |item| item.fetch("status") == "confirmed" }
          {
            "kg" => Canon.decimal_string(confirmed.sum { |item| Canon.decimal(item.fetch("current_kg") || 0) }),
            "qty" => Canon.decimal_string(confirmed.sum { |item| Canon.decimal(item.fetch("current_qty") || 0) }),
            "confirmed_items" => confirmed.length,
            "pending_items" => items.length - confirmed.length
          }
        end

        def pending_item_ids
          @store.load_items.select { |item| item.fetch("status") == "pending" }.map { |item| item.fetch("item_id") }.sort
        end

        def item_ids
          @store.load_items.map { |item| item.fetch("item_id") }.sort
        end

        def state
          items = @store.load_items.map { |item| ItemView.new(item) }
          {
            "cursor" => cursor,
            "totals" => totals(items.map(&:item)),
            "item_ids" => items.map(&:item_id).sort,
            "pending_item_ids" => items.select { |view| view.status == "pending" }.map(&:item_id).sort,
            "items" => items.sort_by(&:item_id).map(&:item),
            "specs" => load_catalog.to_a,
            "published" => published_manifests
          }
        end

        # -------------------------------------------------------------- publication

        def publish(business_date)
          date = Canon.date_string(business_date)
          manifest = @store.read_json(File.join(REPORTS, date, MANIFEST), kind: :report)
          if manifest
            return PublishedReport.new(date, manifest, published(business_date).report)
          end

          report = build_report(date)
          hash = Canon.digest(report)
          staging = File.join(REPORTS, ".staging-#{date}-#{Process.pid}-#{rand(1_000_000)}")

          @store.write_bytes(File.join(staging, "report.json"), ::JSON.generate(report.merge("report_hash" => hash)), kind: :report)
          @store.inject("publish:after-report", {"business_date" => date})
          @store.write_bytes(File.join(staging, "items.ndjson"), report.fetch("items").map { |row| ::JSON.generate(row) + "\n" }.join, kind: :report)
          @store.inject("publish:after-items", {"business_date" => date})
          manifest = {
            "business_date" => date,
            "report_hash" => hash,
            "event_seq" => cursor.fetch("seq"),
            "published_at" => now
          }
          @store.write_bytes(File.join(staging, MANIFEST), ::JSON.generate(manifest), kind: :report)
          @store.inject("publish:before-swap", {"business_date" => date})
          @store.rename(staging, File.join(REPORTS, date))
          @store.inject("publish:after-swap", {"business_date" => date})
          PublishedReport.new(date, manifest, report.merge("report_hash" => hash))
        end

        def published(business_date)
          date = Canon.date_string(business_date)
          manifest = @store.read_json(File.join(REPORTS, date, MANIFEST), kind: :report)
          return nil unless manifest

          report = @store.read_json(File.join(REPORTS, date, "report.json"), kind: :report)
          PublishedReport.new(date, manifest, report)
        end

        def published?(business_date)
          @store.exist?(File.join(REPORTS, Canon.date_string(business_date), MANIFEST))
        end

        def published_manifests
          @store.published_dates.map { |date| @store.read_json(File.join(REPORTS, date, MANIFEST), kind: :report) }
        end

        def report_hash(business_date)
          published(business_date)&.report_hash
        end

        # Raw bytes of the frozen report, used to prove that later revisions
        # and full replays never touch published history.
        def report_bytes(business_date)
          date = Canon.date_string(business_date)
          @store.read_bytes(File.join(REPORTS, date, "report.json"), kind: :report)
        end

        # ---------------------------------------------------------------- rebuild

        def replay
          projection = Projection.new
          applier = Applier.new(projection)
          stats = @store.measure do
            @store.each_ndjson(JOURNAL, kind: :journal) { |event| applier.apply(event) }
            applier.drain_deferred
          end
          ReplayedProjection.new(projection, stats)
        end

        def rebuild!
          replayed = replay
          persist_stats = @store.measure do
            persist_projection(replayed.projection)
            commit_cursor(replayed.seq)
          end
          RebuildOutcome.new(replayed.stats, persist_stats)
        end

        def restart
          committed = cursor
          events, offset = @store.read_from(JOURNAL, committed.fetch("offset"), kind: :journal)
          applied = @store.measure do
            unless events.empty?
              projection = Projection.from_items(load_all_items_hash, load_catalog)
              applier = Applier.new(projection)
              applier.apply_all(events)
              persist_projection(projection)
              refresh_pending_revisions(projection)
            end
            @store.write_json(CURSOR, {"offset" => offset, "seq" => committed.fetch("seq") + events.length}, kind: :cursor)
          end
          RestartOutcome.new(events.length, applied)
        end

        def recover_publications
          removed = @store.staging_dirs
          removed.each { |dir| @store.remove(dir) }
          removed
        end

        def cursor
          @store.read_json(CURSOR, kind: :cursor) || {"offset" => 0, "seq" => 0}
        end

        def journal_events
          events = []
          @store.each_ndjson(JOURNAL, kind: :journal) { |event| events << event }
          events
        end

        private

        def ingest_document(raw, via)
          result = Schemas.document(via).call(stringify(raw))
          unless result.success?
            raise InvalidDocument.new(raw[:document_id] || raw["document_id"], result.errors.to_h)
          end

          Normalizer.document(result)
        end

        def ingest_revision(raw, via)
          type = Canon.string(raw[:type] || raw["type"]).to_s.strip
          schema =
            case type
            when Schemas::QUANTITY_CORRECTION then Schemas.entry(via, :quantity_correction)
            when Schemas::CARTON_SPEC_ERRATUM then Schemas.entry(via, :carton_spec_erratum)
            else raise UnknownRevisionType.new(raw[:revision_id] || raw["revision_id"], type)
            end
          result = schema.call(stringify(raw))
          unless result.success?
            raise InvalidDocument.new(raw[:revision_id] || raw["revision_id"], result.errors.to_h, kind: "revision")
          end

          Normalizer.revision(result)
        end

        # Errata only mark items whose sku and business date the revision
        # covers. Their ids come from the date index, so unrelated stock is
        # never read.
        def projection_for_erratum(revision, catalog)
          dates = revision.fetch("effective_dates")
          skus = revision.fetch("entries").map { |entry| entry.fetch("sku") }
          projection = Projection.from_items({}, catalog)
          ids = dates.product(skus).flat_map do |date, sku|
            @store.read_ids(@store.date_sku_index(date, sku), kind: :index)
          end.uniq
          load_items_by_id(ids).each do |view|
            item = view.item
            next unless item.fetch("current_mode") == "carton"

            projection.put_item(item)
          end
          projection
        end

        # Quantity revisions that arrived before their target document are
        # kept in a small pending file. A new document checks only that file,
        # so a late delivery never scans the whole history.
        def pending_revision_events(item_ids)
          wanted = item_ids.map(&:to_s)
          pending = pending_revisions
          ready, waiting = pending.partition { |event|
            event.dig("revision", "targets").any? { |target| wanted.include?(target.fetch("item_id")) }
          }
          write_pending_revisions(waiting) unless waiting == pending
          ready
        end

        def pending_revisions
          @store.read_ndjson(PENDING_REVISIONS, kind: :state)
        end

        # A restart that replays events touching a queued revision drops it
        # from the queue once its targets exist.
        def refresh_pending_revisions(projection)
          waiting = pending_revisions.reject { |event|
            event.dig("revision", "targets").all? { |target| projection.item(target.fetch("item_id")) }
          }
          write_pending_revisions(waiting)
        end

        def write_pending_revisions(events)
          @store.remove(PENDING_REVISIONS)
          return if events.empty?

          events.each { |event| @store.append_ndjson(PENDING_REVISIONS, event, kind: :state) }
        end

        def earlier_targets(events)
          events.flat_map { |event| event.dig("revision", "targets").map { |target| target.fetch("item_id") } }
            .uniq
            .filter_map { |id| (item = read_item(id)) && ItemView.new(item) }
        end

        def revision_event(revision, digest, projection)
          event = {
            "kind" => revision.fetch("type"),
            "event_id" => "#{revision.fetch("type")}:#{revision.fetch("revision_id")}",
            "seq" => next_seq,
            "content_hash" => digest,
            "revision" => revision
          }

          if revision.fetch("type") == Schemas::CARTON_SPEC_ERRATUM
            event["revision"] = revision.merge(
              "rows" => erratum_rows(revision),
              "affected_item_ids" => projection.items.keys.sort
            )
          end
          event
        end

        def erratum_rows(revision)
          revision.fetch("entries").map do |entry|
            {
              "spec_id" => revision.fetch("spec_id"),
              "sku" => entry.fetch("sku"),
              "business_dates" => revision.fetch("effective_dates"),
              "reviewed_at" => revision.fetch("issued_at"),
              "kg_per_carton" => entry.fetch("kg_per_carton")
            }
          end
        end

        def persist_items(views, catalog = nil)
          items = views.map { |view| view.respond_to?(:item) ? view.item : view }
          by_date = Hash.new { |hash, key| hash[key] = [] }
          by_date_sku = Hash.new { |hash, key| hash[key] = [] }

          items.each do |item|
            by_date[item.fetch("business_date")] << item.fetch("item_id")
            by_date_sku[[item.fetch("business_date"), item.fetch("sku")]] << item.fetch("item_id")
          end

          offsets = @store.append_items(items, kind: :item)
          offsets.each { |id, offset| item_offsets[id] = offset }
          @store.write_item_offsets(item_offsets)

          by_date.each { |date, ids| @store.append_ids(@store.date_index(date), ids, kind: :index) }
          by_date_sku.each do |(date, sku), ids|
            @store.append_ids(@store.date_sku_index(date, sku), ids, kind: :index)
          end
        end

        def persist_projection(projection)
          tmp = "#{@store.item_log}.tmp-#{Process.pid}"
          FileUtils.mkdir_p(File.dirname(@store.path(tmp)))
          @item_offsets = {}
          offset = 0
          File.open(@store.path(tmp), "wb") do |file|
            projection.items.sort_by { |id, _| id }.each do |id, item|
              line = ::JSON.generate(item)
              @item_offsets[id] = offset
              file.write(line + "\n")
              offset += line.bytesize + 1
              @store.track_write(:item, file: false)
            end
          end
          File.rename(@store.path(tmp), @store.path(@store.item_log))
          @store.write_item_offsets(@item_offsets)

          FileUtils.rm_rf(@store.path("index", "dates")) if @store.exist?("index/dates")
          projection.items.values.group_by { |item| item.fetch("business_date") }.each do |date, items|
            @store.append_ids(@store.date_index(date), items.map { |item| item.fetch("item_id") }, kind: :index)
            items.group_by { |item| item.fetch("sku") }.each do |sku, grouped|
              @store.append_ids(@store.date_sku_index(date, sku), grouped.map { |item| item.fetch("item_id") }, kind: :index)
            end
          end
          persist_specs(projection.catalog)
        end

        def persist_specs(catalog)
          @store.write_json(SPECS, {"rows" => catalog.to_a}, kind: :spec)
        end

        def load_catalog
          data = @store.read_json(SPECS, kind: :spec)
          SpecCatalog.new(data ? data.fetch("rows") : [])
        end

        def load_all_items_hash
          @store.load_items.each_with_object({}) { |item, hash| hash[item.fetch("item_id")] = item }
        end

        def load_items_map(ids)
          ids.uniq.each_with_object({}) do |id, hash|
            item = read_item(id)
            hash[id] = item if item
          end
        end

        def load_items_by_id(ids)
          ids.sort.filter_map do |id|
            item = read_item(id)
            item && ItemView.new(item)
          end
        end

        def read_item(item_id)
          offset = item_offsets[item_id]
          offset && @store.read_item_at(offset, kind: :item)
        end

        def item_offsets
          @item_offsets ||= @store.read_item_offsets || begin
            offsets = {}
            @store.each_item_record { |item, offset| offsets[item.fetch("item_id")] = offset }
            @store.write_item_offsets(offsets)
            offsets
          end
        end

        def write_seen(kind, id, digest, committed)
          @store.write_json(
            @store.seen_path(kind, id),
            {"id" => id, "content_hash" => digest, "event" => committed},
            kind: :seen
          )
        end

        def append(event)
          @store.append_ndjson(JOURNAL, event, kind: :journal)
        end

        def commit_cursor(seq)
          @store.write_json(CURSOR, {"offset" => @store.file_size(JOURNAL), "seq" => seq}, kind: :cursor)
        end

        def next_seq
          cursor.fetch("seq") + 1
        end

        def build_report(date)
          views = load_items_by_id(@store.read_ids(@store.date_index(date), kind: :index))
          rows = views.sort_by { |view| [view.document_id, view.item_id] }.map do |view|
            {
              "item_id" => view.item_id,
              "document_id" => view.document_id,
              "sku" => view.sku,
              "form" => view.form,
              "status" => view.status,
              "qty" => view.qty,
              "mode" => view.mode,
              "kg" => view.kg,
              "spec" => view.spec
            }
          end
          confirmed = rows.select { |row| row.fetch("status") == "confirmed" }
          {
            "business_date" => date,
            "items" => rows,
            "totals" => {
              "kg" => Canon.decimal_string(confirmed.sum { |row| Canon.decimal(row.fetch("kg") || 0) }),
              "qty" => Canon.decimal_string(confirmed.sum { |row| Canon.decimal(row.fetch("qty") || 0) }),
              "confirmed_items" => confirmed.length,
              "pending_items" => rows.length - confirmed.length
            }
          }
        end

        # Accept either a hash or keyword-style fields. Ruby 4 no longer
        # converts trailing keywords into a positional hash automatically.
        def payload(raw, fields)
          return raw if fields.empty?
          return fields if raw.nil?

          raw.is_a?(Hash) ? raw.merge(fields) : raw
        end

        def assert_via!(entry)
          return if %i[params json].include?(entry)

          raise ArgumentError, "unknown schema entry point #{entry.inspect}, expected :params or :json"
        end

        def stringify(raw)
          case raw
          when Hash
            raw.each_with_object({}) do |(key, value), result|
              result[key.to_s] =
                case value
                when Hash then stringify(value)
                when Array then value.map { |entry| entry.is_a?(Hash) ? stringify(entry) : entry }
                else value
                end
            end
          else
            raw
          end
        end

        def now
          (@clock ? @clock.call : Time.now).utc.iso8601
        end
      end
    end
  end
end
