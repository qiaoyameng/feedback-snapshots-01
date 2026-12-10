# frozen_string_literal: true

require 'time'

require 'httparty/daily_report/cache'
require 'httparty/daily_report/ledger'
require 'httparty/daily_report/fetcher'

module HTTParty
  # Models a daily report published in two halves.
  #
  #   * The legacy endpoint still serves the whole region (12 items before the
  #     split, 13 after it). It remains readable while the new halves fill in.
  #   * The new layout has two entry-points, "south" and "north". Each declares
  #     its own region and batch, and both may share one real detail.
  #
  # The report is only complete once both declared regions are confirmed. A
  # north region that is still being delivered is reported as pending, and the
  # evidence that it was pending survives its later confirmation.
  #
  #   report = HTTParty::DailyReport.new
  #   report.confirm_south(url, batch: '2026-12-11')
  #   report.confirm_north(url, batch: '2026-12-11')
  #   report.complete?     # => true
  #   report.south_rows    # => [...]
  #
  # The ledger is immutable: every call returns a Receipt and records it; the
  # document is a snapshot that can be turned into a hash or JSON.
  class DailyReport
    DEFAULT_SOUTH_ENTRY = :south
    DEFAULT_NORTH_ENTRY = :north
    DEFAULT_LEGACY_ENTRY = :legacy

    attr_reader :store, :ledger, :request_headers, :clock, :transport

    def initialize(store: nil, request_headers: nil, clock: nil, batch: nil, transport: nil)
      @clock = clock || -> { Time.now }
      @store = store || Store.new
      @request_headers = request_headers || {}
      @ledger = Ledger.new(batch: batch)
      @transport = transport
    end

    # -- entry-points ------------------------------------------------------

    # Fetch and record the south half. Two entry-points may declare the same
    # south region: the second one gets a receipt too, but reuses the shared
    # detail instead of re-fetching the body when it has already been confirmed.
    def confirm_south(url, entry: DEFAULT_SOUTH_ENTRY, batch: nil, date: nil,
                      replay: false, region: :south, headers: {}, options: {})
      fetch_region(
        url,
        region: region,
        entry: entry,
        batch: batch,
        date: date,
        replay: replay,
        headers: headers,
        options: options
      )
    end

    # Fetch and record the north half. Until it delivers its full set the
    # receipt is pending and the whole report is incomplete.
    def confirm_north(url, entry: DEFAULT_NORTH_ENTRY, batch: nil, date: nil,
                      replay: false, region: :north, headers: {}, options: {})
      fetch_region(
        url,
        region: region,
        entry: entry,
        batch: batch,
        date: date,
        replay: replay,
        headers: headers,
        options: options
      )
    end

    # Fetch the legacy whole-region report. It is stored as evidence, never as a
    # substitute for a region that has not been confirmed.
    def confirm_legacy(url, entry: DEFAULT_LEGACY_ENTRY, batch: nil, date: nil,
                       replay: false, region: :legacy, headers: {}, options: {})
      fetch_region(
        url,
        region: region,
        entry: entry,
        batch: batch,
        date: date,
        replay: replay,
        headers: headers,
        options: options
      )
    end

    alias fetch_legacy confirm_legacy
    alias legacy_report confirm_legacy

    # Fetch both halves. The north call does not run until the south is
    # confirmed, so the document can never claim a north report that never
    # arrived.
    def confirm_both(south_url, north_url, batch: nil, date: nil,
                     south_options: {}, north_options: {}, replay: false)
      south = confirm_south(south_url, batch: batch, date: date,
                                        replay: replay, options: south_options)
      return document unless south.confirmed?

      confirm_north(north_url, batch: batch, date: date,
                              replay: replay, options: north_options)
      to_document
    end

    # -- queries ------------------------------------------------------------

    def document
      @ledger.to_document
    end

    alias to_document document
    alias report document

    def south
      @ledger.south
    end

    def north
      @ledger.north
    end

    def legacy
      @ledger.legacy
    end

    def south_receipts
      @ledger.south_receipts
    end

    def confirmed_regions
      @ledger.confirmed_regions
    end

    def pending_regions
      @ledger.pending_regions
    end

    def south_confirmed?
      @ledger.confirmed?(:south)
    end

    def north_confirmed?
      @ledger.confirmed?(:north)
    end

    def north_pending?
      !north_confirmed?
    end

    def incomplete?
      !north_confirmed?
    end

    alias pending? incomplete?

    def complete?
      !incomplete?
    end

    alias finished? complete?

    def legacy_available?
      !legacy.nil?
    end

    def rows
      document.rows
    end

    def south_rows
      document.south ? Array(document.south.rows) : []
    end

    def north_rows
      document.north ? Array(document.north.rows) : []
    end

    def total
      document.total
    end

    alias count total

    def legacy_total
      legacy ? legacy.row_count : nil
    end

    def to_h
      document.to_h
    end

    def to_json(*args)
      to_h.to_json(*args)
    end

    def clear
      @ledger = Ledger.new(batch: @ledger.batch)
      @store.clear
      self
    end

    def inspect
      "#<#{self.class} complete=#{complete?} south=#{south&.status.inspect} " \
        "north=#{north&.status.inspect} legacy=#{legacy_available?}>"
    end

    # Convenience entry point. With no URL it builds a report; with a URL it
    # fetches one declared region and returns the report.
    #
    #   HTTParty::DailyReport.call(url, region: :south, batch: '2026-12-11')
    #   HTTParty::DailyReport.call(url, region: :north, batch: '2026-12-11')
    def self.call(url = nil, region: :south, store: nil, request_headers: nil,
                  clock: nil, batch: nil, date: nil, entry: nil, transport: nil,
                  replay: false, headers: {}, options: {})
      report = new(
        store: store,
        request_headers: request_headers,
        clock: clock,
        batch: batch,
        transport: transport
      )
      return report if url.nil?

      entry ||= region
      case region.to_sym
      when :north
        report.confirm_north(url, entry: entry, batch: batch, date: date, replay: replay,
                                  headers: headers, options: options)
      when :legacy
        report.confirm_legacy(url, entry: entry, batch: batch, date: date, replay: replay,
                                   headers: headers, options: options)
      else
        report.confirm_south(url, entry: entry, batch: batch, date: date, replay: replay,
                                  headers: headers, options: options)
      end
    end

    private

    def fetch_region(url, region:, entry:, batch:, date:, replay:, headers:, options:)
      declaration = Declaration.new(
        region: region,
        batch: batch,
        date: date,
        entry: entry,
        options: options
      )

      # A replayed, already-confirmed source is answered from stored evidence;
      # its body is not requested a second time.
      if replay
        existing = @ledger.receipt(region, source_id: entry)
        return existing if existing&.confirmed?
      end

      fetcher = Fetcher.new(
        store: @store,
        request_headers: request_headers.merge(headers),
        clock: @clock,
        transport: transport
      )

      receipt = fetcher.call(
        url: url,
        declaration: declaration,
        options: options.merge(replay: replay)
      )

      receipt = preserve_confirmed(receipt)
      @ledger.record(receipt)
      receipt
    end

    # A re-fetch of an already-confirmed source must not downgrade its receipt
    # to pending. The source is keyed by its declared entry-point, so the
    # comparison is stable even for a body without an id header.
    def preserve_confirmed(receipt)
      return receipt if receipt.confirmed?
      return receipt if receipt.legacy?
      existing = @ledger.receipt(receipt.region, source_id: receipt.source_id)
      return receipt unless existing&.confirmed?
      existing
    end
  end
end
