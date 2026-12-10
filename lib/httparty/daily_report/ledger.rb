# frozen_string_literal: true

require 'time'
require 'json'

require 'httparty/daily_report/cache'

module HTTParty
  # A daily report published in two halves: the south region and the north
  # region, each with its own entry-point. This namespace classifies one fetch
  # of one region and keeps the result as an immutable receipt.
  #
  # It never treats a prefix as final: a receipt whose north region is not yet
  # confirmed stays pending, and later confirmations are appended without
  # discarding the earlier evidence of what was still outstanding.
  class DailyReport
    # A single region's immutable result. The receipt exposes both reader
    # methods and hash-style access (receipt[:status]) for convenience.
    class Receipt
      STATUSES = %i[
        ok empty pending pending_north stale not_modified error parse_error
        compression_failed encoding_error missing_detail legacy mismatch
      ].freeze

      attr_reader :region, :batch, :status, :detail, :rows, :errors, :metadata,
                  :source, :request_url, :request_headers,
                  :requested_at, :code, :body, :headers

      def initialize(region:, batch: nil, status:, detail: nil, rows: [],
                     errors: [], metadata: {}, source: nil, source_id: nil,
                     request_url: nil, request_headers: nil, requested_at: nil,
                     code: nil, body: nil, headers: nil)
        @region = region.nil? ? nil : region.to_sym
        @batch = batch
        @status = status.to_sym
        @detail = normalize_detail(detail)
        @rows = Array(rows)
        @errors = Array(errors)
        @metadata = metadata.dup
        @source = source
        @source_id = source_id
        @request_url = request_url
        @request_headers = request_headers ? request_headers.dup : {}
        @requested_at = requested_at
        @code = code
        @body = body
        @headers = headers
        freeze_values
      end

      def key
        @detail && @detail[:key]
      end

      def etag
        @metadata && @metadata[:etag]
      end

      def last_modified
        @metadata && @metadata[:last_modified]
      end

      def id
        @metadata && @metadata[:id]
      end

      def body_bytes
        @body.to_s.bytesize
      end

      def row_count
        @rows.size
      end

      def percentage
        @detail && @detail[:percentage]
      end

      def received_count
        value = @detail && @detail[:received]
        value.nil? ? row_count : value
      end

      def expected_count
        value = @detail && @detail[:expected]
        value.nil? ? row_count : value
      end

      def missing_count
        @detail && @detail[:missing]
      end

      def missing_rows
        @detail ? Array(@detail[:missing_rows]) : []
      end

      def legacy_rows
        @detail ? Array(@detail[:legacy_rows]) : []
      end

      def legacy_echo?
        !!(detail && @detail[:legacy_echo])
      end

      def returned
        @detail && @detail[:returned]
      end

      def source_id
        @source_id || id || @region
      end

      def from_cache?
        @source == :cache
      end

      def revalidated?
        @source == :revalidated
      end

      def replayed?
        @source == :replay
      end

      def status?(value)
        @status == value.to_sym
      end

      def ok?
        @status == :ok
      end

      def empty?
        @status == :empty
      end

      def pending?
        @status == :pending
      end

      def pending_north?
        @status == :pending_north
      end

      def incomplete?
        pending? || pending_north?
      end

      def stale?
        @status == :stale
      end

      alias superseded? stale?

      def mismatch?
        @status == :mismatch
      end

      def not_modified?
        @status == :not_modified
      end

      def legacy?
        @region == :legacy || @status == :legacy
      end

      def error?
        %i[error parse_error compression_failed encoding_error missing_detail].include?(@status)
      end

      def confirmed?
        ok? || empty?
      end

      alias successful? confirmed?

      # True when this response was accepted for the declaration it answered.
      # A stale attempt (the body was for another region) and a legacy echo
      # (the body was the whole region) did not take effect for this half.
      def effective?
        ok? || empty? || legacy?
      end

      alias applied? effective?

      def finalized?
        !incomplete?
      end

      alias settled? finalized?

      def complete?
        ok?
      end

      def region?(value)
        @region == (value.nil? ? nil : value.to_sym)
      end

      def detail?
        !@detail.nil?
      end

      def to_h
        {
          region: region,
          batch: batch,
          status: status,
          detail: detail,
          rows: rows,
          errors: errors,
          metadata: metadata,
          source: source,
          source_id: source_id,
          code: code
        }
      end

      def [](name)
        key = name.to_sym
        return public_send(key) if respond_to?(key)
        return detail[key] if detail && detail.key?(key)
        metadata[key]
      end

      def fetch(name, default = nil)
        value = self[name]
        value.nil? ? default : value
      end

      def key?(name)
        key = name.to_sym
        respond_to?(key) || (detail && detail.key?(key)) || metadata.key?(key)
      end

      def to_json(*args)
        to_h.to_json(*args)
      end

      def inspect
        "#<#{self.class} region=#{region} status=#{status} " \
          "rows=#{row_count} source=#{source_id.inspect}>"
      end

      # Receipts are immutable: the arrays/hashes they hold are frozen so a
      # later north confirmation can never delete the record of an earlier gap.
      def freeze_values
        @detail&.each_value do |value|
          value.freeze if value.is_a?(Array) || value.is_a?(Hash)
        end
        @detail&.freeze
        @rows.freeze
        @errors.freeze
        @metadata.freeze
        @headers&.freeze
        freeze
      end

      private

      def normalize_detail(detail)
        return nil if detail.nil?
        return detail if detail.is_a?(Hash)
        detail.respond_to?(:to_h) ? detail.to_h : nil
      end
    end

    # The assembled daily report. It exposes the south and north receipts (one
    # per entry-point/source), any legacy whole-region report that was still
    # readable before the split, and the immutable history of what was pending
    # at each stage.
    class Document
      attr_reader :south, :south_receipts, :north, :north_receipts, :legacy, :batch, :history

      def initialize(south:, north:, south_receipts: nil, north_receipts: nil,
                     legacy: nil, batch: nil, history: [])
        @south = south
        @south_receipts = south_receipts || Array(south)
        @north = north
        @north_receipts = north_receipts || Array(north)
        @legacy = legacy
        @batch = batch
        @history = history
        freeze
      end

      def south_confirmed?
        south_receipts.any?(&:confirmed?)
      end

      def north_confirmed?
        !north.nil? && north.confirmed?
      end

      def north_pending?
        !north_confirmed?
      end

      def north_missing?
        north.nil? || (north.incomplete? && north.received_count.to_i <= 0)
      end

      def incomplete?
        !north_confirmed?
      end

      alias pending? incomplete?

      def complete?
        !incomplete?
      end

      def legacy_available?
        !legacy.nil?
      end

      def status
        return :legacy_only if south.nil? && north.nil? && legacy_available?
        return :pending if south.nil?
        return :pending_north if south_confirmed? && !north_confirmed?
        return :ok if south_confirmed? && north_confirmed?

        south.incomplete? ? :pending : :pending_north
      end

      def confirmed_regions
        regions = []
        regions << :south if south_confirmed?
        regions << :north if north_confirmed?
        regions
      end

      # Which halves are outstanding now.
      def pending_regions
        regions = []
        regions << :south unless south_confirmed?
        regions << :north unless north_confirmed?
        regions
      end

      # Which halves were outstanding at any earlier stage. The north arriving
      # must not erase the evidence that it once had to be filled in.
      def pending_history
        pending_statuses = %i[pending pending_north missing_detail]
        entries = history.select { |event| pending_statuses.include?(event[:status].to_sym) }
        # The north receipt itself is durable evidence of the gap even when the
        # ledger was built without an ordered history.
        entries << { region: north.region, status: north.status, at: nil } if north&.incomplete?
        entries
      end

      def was_pending?(region)
        symbol = region.to_sym
        return true if pending_history.any? { |event| event[:region].to_sym == symbol }
        current = symbol == :north ? north : south
        !current.nil? && current.incomplete?
      end

      # Rows from the primary receipt of each region. Two south entry-points
      # share one real detail, so the same south rows are not counted twice.
      def rows
        return [] if south.nil? && north.nil?
        Array(south&.rows).uniq + Array(north&.rows)
      end

      def row_count
        rows.size
      end

      alias total row_count

      def receipts
        south_receipts + north_receipts
      end

      def receipt_for(region, source_id: nil)
        collection = region.to_sym == :south ? south_receipts : north_receipts
        if source_id
          collection.find { |receipt| receipt.source_id.to_s == source_id.to_s }
        else
          collection.first
        end
      end

      def to_h
        {
          status: status,
          complete: complete?,
          pending_regions: pending_regions,
          confirmed_regions: confirmed_regions,
          was_pending: { south: was_pending?(:south), north: was_pending?(:north) },
          total: total,
          south: south&.to_h,
          south_receipts: south_receipts.map(&:to_h),
          north: north&.to_h,
          legacy: legacy&.to_h
        }
      end

      def inspect
        "#<#{self.class} status=#{status} south=#{south&.status.inspect} " \
          "north=#{north&.status.inspect} legacy=#{legacy_available?}>"
      end
    end

    # Holds every source's latest immutable receipt plus the ordered history of
    # confirmations, so a north confirmation never erases what was previously
    # outstanding.
    class Ledger
      attr_reader :batch

      def initialize(batch: nil)
        @batch = batch
        @receipts = {}
        @history = []
        @legacy = nil
        @mutex = Mutex.new
      end

      def record(receipt, at: nil)
        @mutex.synchronize do
          @receipts[receipt_key(receipt)] = receipt
          @legacy = receipt if receipt.legacy?
          @history << {
            region: receipt.region,
            status: receipt.status,
            source: receipt.source_id,
            batch: receipt.batch,
            at: at || Time.now
          }.freeze
          self
        end
      end

      def legacy=(receipt)
        @mutex.synchronize { @legacy = receipt }
      end

      def legacy
        @mutex.synchronize { @legacy }
      end

      # Latest receipt for a region from any source, or for a specific source.
      def receipt(region, source_id: nil)
        symbol = normalize(region)
        @mutex.synchronize do
          if source_id
            @receipts[receipt_key_for(symbol, source_id)]
          else
            @receipts.values.reverse.find { |candidate| candidate.region == symbol }
          end
        end
      end

      def receipts_for(region)
        symbol = normalize(region)
        @mutex.synchronize do
          @receipts.values.select do |candidate|
            candidate.region == symbol && !candidate.legacy?
          end
        end
      end

      def south
        receipt(:south)
      end

      def north
        receipt(:north)
      end

      def south_receipts
        receipts_for(:south)
      end

      def confirmed_receipts_for(region)
        receipts_for(region).select(&:confirmed?)
      end

      def pending_regions
        %i[south north].reject { |region| confirmed?(region) }
      end

      def confirmed_regions
        %i[south north].select { |region| confirmed?(region) }
      end

      def confirmed?(region)
        receipt(region)&.confirmed? || false
      end

      def to_document
        south_all = receipts_for(:south)
        north_all = receipts_for(:north)
        primary_south = south_all.find(&:confirmed?) || south_all.last
        primary_north = north_all.reverse.find(&:confirmed?) || north_all.last
        # A region with two entry-points keeps both receipts, but the rows are
        # shared, so the document counts the primary once.
        Document.new(
          south: primary_south,
          south_receipts: south_all,
          north: primary_north,
          north_receipts: north_all,
          legacy: @legacy,
          batch: batch,
          history: history
        )
      end

      # Ordered trail of what was still pending at each recorded stage. This is
      # evidence, not a status: it is never rewritten when later receipts land.
      def history
        @mutex.synchronize { @history.dup }
      end

      alias trail history

      def to_h
        to_document.to_h.merge(history: history.map { |event| event.merge(at: event[:at].to_s) })
      end

      private

      def receipt_key(receipt)
        receipt_key_for(receipt.region, receipt.source_id)
      end

      def receipt_key_for(region, source_id)
        [normalize(region), source_id.to_s]
      end

      def normalize(region)
        region.is_a?(String) || region.is_a?(Symbol) ? region.to_sym : region
      end
    end
  end
end
