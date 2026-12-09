# frozen_string_literal: true

module Dry
  module Schema
    module Inventory
      # In-memory projection built by applying journal events.
      #
      # The projection is the single source of truth for both live queries and
      # replays; nothing recomputes amounts from persisted snapshots.
      #
      # @api private
      class Projection
        attr_reader :documents, :items, :revisions, :spec_rows, :seq

        def self.from_items(items, catalog)
          projection = new
          projection.instance_variable_set(:@spec_rows, catalog.to_a)
          projection.instance_variable_set(:@catalog, catalog.dup)
          items.each_value { |item| projection.put_item(deep_dup(item)) } if items.is_a?(Hash)
          Array(items).each { |item| projection.put_item(deep_dup(item)) } unless items.is_a?(Hash)
          projection
        end

        def self.deep_dup(value)
          case value
          when Hash then value.each_with_object({}) { |(key, item), result| result[key] = deep_dup(item) }
          when Array then value.map { |item| deep_dup(item) }
          else value
          end
        end

        def initialize
          @documents = {}
          @items = {}
          @revisions = {}
          @spec_rows = []
          @catalog = SpecCatalog.new
          @deferred = []
          @seq = 0
        end

        def catalog
          @catalog ||= SpecCatalog.new(@spec_rows)
        end

        def add_spec_rows(rows)
          rows.each { |row| @spec_rows << row }
          @catalog = nil
        end

        def register_document(id, meta)
          @documents[id] = meta
        end

        def register_revision(id, meta)
          @revisions[id] = meta
        end

        def item(id)
          @items[id]
        end

        def put_item(item)
          @items[item.fetch("item_id")] = item
        end

        def pending_items
          @items.values.select { |item| item.fetch("status") == "pending" }
            .sort_by { |item| item.fetch("item_id") }
        end

        def confirmed_items
          @items.values.select { |item| item.fetch("status") == "confirmed" }
        end

        # Revisions that reference items not yet delivered stay queued. They are
        # retried after the next document arrives and on replay.
        def defer(event)
          @deferred << event
        end


        def take_deferred
          events = @deferred
          @deferred = []
          events
        end

        def advance(seq)
          @seq = seq if seq > @seq
        end
      end
    end
  end
end
