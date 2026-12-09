# frozen_string_literal: true

require 'set'

# DataWarehouse ingests versioned, paged deliveries from source regions.
#
# Every (device, column) fact ends up in one of four explicit outcomes:
#   :pending - the source region has not completed its delivery yet, so no
#              destructive projection is allowed and issued facts stay visible
#   :missing - the delivered page header did not carry the column; the prior
#              adopted fact must be preserved instead of being treated as a clear
#   :zero    - the column was delivered with a genuine zero value
#   :cleared - the source explicitly revoked the column (an approved clear)
module DataWarehouse
  class Error < StandardError; end

  class IncompleteDelivery < Error; end

  class DeliveryConflict < Error; end

  class DeliveryMismatch < Error; end

  class UnknownRevision < Error; end

  # Cell is the adopted fact for one (device, column) pair. A column that is
  # missing from a delivery never produces a Cell, so earlier facts survive.
  class Cell
    attr_reader :value, :revision, :page_no, :region

    def initialize(value:, revision:, page_no:, region:, cleared: false)
      @value = value
      @revision = revision
      @page_no = page_no
      @region = region
      @cleared = cleared
      freeze
    end

    def cleared?
      @cleared
    end

    def zero?
      !@cleared && @value == 0
    end

    def ==(other)
      other.is_a?(Cell) &&
        value == other.value &&
        revision == other.revision &&
        page_no == other.page_no &&
        region == other.region &&
        cleared? == other.cleared?
    end
    alias eql? ==

    def hash
      [value, revision, page_no, region, @cleared].hash
    end
  end

  # Page is one parsed page of a regional delivery. `header` lists only the
  # columns the page actually carries; legacy headers may omit columns.
  class Page
    attr_reader :region, :revision, :page_no, :page_count,
                :record_count, :header, :rows, :clears

    def initialize(region:, revision:, page_no:, page_count:, record_count:,
                   header:, rows: nil, clears: nil)
      @region = region.to_sym
      @revision = Integer(revision)
      @page_no = Integer(page_no)
      @page_count = Integer(page_count)
      @record_count = Integer(record_count)
      @header = header.map(&:to_sym).freeze
      @rows = (rows || {}).transform_values { |columns| columns.transform_keys(&:to_sym) }
      @clears = (clears || {}).transform_values { |columns| columns.map(&:to_sym) }
      validate!
      freeze
    end

    def ==(other)
      other.is_a?(Page) &&
        region == other.region &&
        revision == other.revision &&
        page_no == other.page_no &&
        page_count == other.page_count &&
        record_count == other.record_count &&
        header == other.header &&
        rows == other.rows &&
        clears == other.clears
    end
    alias eql? ==

    def hash
      [region, revision, page_no].hash
    end

    def empty?
      rows.empty? && clears.empty?
    end

    def record_ids
      rows.keys | clears.keys
    end

    private

    def validate!
      raise DeliveryMismatch, "page #{page_no} outside page_count #{page_count}" unless
        page_no.between?(1, page_count)
      raise DeliveryMismatch, "record_count does not match records on page #{page_no}" unless
        record_ids.size == record_count
      rows.each_value do |columns|
        unknown = columns.keys - header
        raise DeliveryMismatch, "row carries columns absent from header: #{unknown.join(', ')}" unless
          unknown.empty?
      end
    end
  end

  # Delivery collects the pages of one (region, revision) submission behind a
  # separate coverage manifest. Nothing it contains is projected until the
  # manifest confirms every page and every expected record has arrived.
  class Delivery
    attr_reader :region, :revision, :pages, :manifest

    def initialize(region, revision)
      @region = region.to_sym
      @revision = Integer(revision)
      @pages = {}
      @manifest = nil
      @complete = false
    end

    def complete?
      @complete
    end

    def add_page(page)
      raise DeliveryMismatch, 'page belongs to another delivery' unless
        page.region == region && page.revision == revision
      raise DeliveryConflict, "delivery #{region}@#{revision} is already issued" if complete?

      existing = @pages[page.page_no]
      if existing
        return self if existing == page

        raise DeliveryConflict, "conflicting resend of page #{page.page_no}"
      end
      @pages[page.page_no] = page
      self
    end

    def mark_complete(manifest)
      coverage = manifest.transform_keys { |page_no| Integer(page_no) }
                         .transform_values { |count| Integer(count) }
      expected_pages = coverage.keys.sort
      raise IncompleteDelivery, 'manifest pages do not match delivered pages' unless
        expected_pages == @pages.keys.sort
      coverage.each do |page_no, expected_count|
        page = @pages.fetch(page_no)
        unless page.record_count == expected_count && page.record_ids.size == expected_count
          raise IncompleteDelivery, "record count mismatch on page #{page_no}"
        end
      end
      @manifest = coverage
      @complete = true
      self
    end

    def page_containing(device_id)
      @pages.values.find { |page| page.rows.key?(device_id) || page.clears.key?(device_id) }
    end

    def clears?(device_id, column)
      page = page_containing(device_id)
      page && page.clears.fetch(device_id, []).include?(column.to_sym)
    end

    def value_for(device_id, column)
      page_containing(device_id)&.rows&.dig(device_id, column.to_sym)
    end

    def delivered_record_count
      @pages.values.sum { |page| page.record_ids.size }
    end

    def cleared_column_count
      @pages.values.sum { |page| page.clears.values.sum(&:size) }
    end

    def summary
      {
        region: region,
        revision: revision,
        complete: complete?,
        pages: @pages.keys.sort,
        manifest: @manifest&.dup,
        delivered_records: delivered_record_count,
        cleared_columns: cleared_column_count
      }
    end
  end

  # Immutable projection of every adopted fact as of one revision.
  class RevisionSnapshot
    attr_reader :revision

    def initialize(revision, facts, device_regions, region_devices)
      @revision = revision
      @facts = facts.transform_values { |columns| columns.dup.freeze }.freeze
      @device_regions = device_regions.dup.freeze
      @region_devices = region_devices.transform_values { |ids| ids.dup.freeze }.freeze
      freeze
    end

    def facts_for(device_id)
      @facts[device_id] || {}
    end

    def cell(device_id, column)
      @facts.dig(device_id, column.to_sym)
    end

    def region_of(device_id)
      @device_regions[device_id]
    end

    def regions
      @region_devices.keys.sort
    end

    def device_ids(region)
      (@region_devices[region.to_sym] || []).to_a.sort
    end

    def device?(device_id)
      @device_regions.key?(device_id)
    end

    def adopted_columns(device_id)
      (facts_for(device_id)).transform_values(&:revision)
    end

    def subtotal(region, column)
      device_ids(region).sum do |device_id|
        cell = cell(device_id, column)
        next 0 if cell.nil? || cell.cleared?

        cell.value.is_a?(Numeric) ? cell.value : 0
      end
    end
  end

  # Mutable builder used while replaying issued deliveries in revision order.
  class ProjectionState
    def initialize
      @facts = {}
      @device_regions = {}
      @region_devices = {}
    end

    def apply(page)
      page.rows.each do |device_id, columns|
        locate(device_id, page.region)
        columns.each do |column, value|
          next if value.nil?

          @facts[device_id][column] = Cell.new(
            value: value, revision: page.revision,
            page_no: page.page_no, region: page.region
          )
        end
      end
      page.clears.each do |device_id, columns|
        locate(device_id, page.region)
        columns.each do |column|
          @facts[device_id][column] = Cell.new(
            value: nil, revision: page.revision,
            page_no: page.page_no, region: page.region, cleared: true
          )
        end
      end
    end

    def snapshot(revision)
      RevisionSnapshot.new(revision, @facts, @device_regions, @region_devices)
    end

    private

    def locate(device_id, region)
      previous = @device_regions[device_id]
      if previous.nil?
        @device_regions[device_id] = region
        @facts[device_id] ||= {}
        (@region_devices[region] ||= Set.new) << device_id
      elsif previous != region
        @region_devices[previous].delete(device_id)
        @region_devices.delete(previous) if @region_devices[previous].empty?
        (@region_devices[region] ||= Set.new) << device_id
        @device_regions[device_id] = region
      end
    end
  end

  # Warehouse owns the delivery inbox, the revision chain and the projections.
  class Warehouse
    def initialize
      @deliveries = {}
      @snapshots = {}
    end

    def delivery_for(region, revision)
      key = [region.to_sym, Integer(revision)]
      @deliveries[key] ||= Delivery.new(region, revision)
    end

    def ingest(page)
      delivery_for(page.region, page.revision).add_page(page)
    end

    def mark_complete(region, revision, manifest)
      delivery_for(region, revision).mark_complete(manifest)
      rebuild!
      delivery_for(region, revision)
    end

    def reopen(region, revision)
      key = [region.to_sym, Integer(revision)]
      delivery = @deliveries[key]
      if delivery&.complete?
        raise DeliveryConflict, "delivery #{region}@#{revision} is already issued"
      end

      @deliveries.delete(key)
      delivery_for(region, revision)
    end

    def status(region, revision)
      delivery = @deliveries[[region.to_sym, Integer(revision)]]
      return :unknown if delivery.nil?

      delivery.complete? ? :complete : :pending
    end

    def pending_regions
      @deliveries.values.reject(&:complete?).map(&:region).uniq.sort
    end

    def outcome(region, revision, device_id, column)
      delivery = @deliveries[[region.to_sym, Integer(revision)]]
      return :pending if delivery.nil? || !delivery.complete?

      page = delivery.page_containing(device_id)
      return :missing if page.nil?
      return :cleared if delivery.clears?(device_id, column)

      if page.header.include?(column.to_sym) &&
         page.rows.dig(device_id, column.to_sym) != nil
        return delivery.value_for(device_id, column) == 0 ? :zero : :value
      end

      :missing
    end

    def delivery_summary(region, revision)
      delivery = @deliveries.fetch([region.to_sym, Integer(revision)]) do
        raise UnknownRevision, "no delivery #{region}@#{revision}"
      end
      delivery.summary
    end

    def revisions
      @snapshots.keys.sort
    end

    def revision(revision)
      @snapshots.fetch(Integer(revision)) do
        raise UnknownRevision, "revision #{revision} has no issued snapshot"
      end
    end

    def projection
      revision_number = revisions.last
      revision_number ? @snapshots[revision_number] : EMPTY_PROJECTION
    end

    private

    def rebuild!
      @snapshots.clear
      state = ProjectionState.new
      @deliveries.values.select(&:complete?)
               .group_by(&:revision)
               .sort_by(&:first)
               .each do |revision_number, deliveries|
                 deliveries.sort_by(&:region).each do |delivery|
                   delivery.pages.values.sort_by(&:page_no).each do |page|
                     state.apply(page)
                   end
                 end
                 @snapshots[revision_number] = state.snapshot(revision_number)
               end
    end

    EMPTY_PROJECTION = RevisionSnapshot.new(nil, {}, {}, {}).freeze
  end
end
