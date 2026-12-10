# frozen_string_literal: true

require 'zlib'
require 'stringio'
require 'csv'

module HTTParty
  # Inventory manifest intake for the legacy compressed receiving endpoint.
  #
  # The endpoint delivers compressed CSV inventory lists.  Real deliveries go
  # wrong in three distinguishable ways:
  #
  # * the transport compression is truncated or corrupt
  #   ({STATUS_COMPRESSION_FAILED});
  # * the declared character set disagrees with the actual bytes
  #   ({STATUS_ENCODING_ERROR});
  # * the response is perfectly healthy and the CSV header is compliant but
  #   contains no records ({STATUS_EMPTY}).
  #
  # Rows that are genuinely deliverable are always retained: a row whose
  # business fields are missing is reported separately instead of discarding
  # the whole manifest.  The one-shot entry point ({.call}) and the
  # segment-by-segment entry point ({Stream}) run the same pipeline on the
  # same bytes and therefore produce the same business receipt.  A stream that
  # has only received a prefix is never reported as settled.
  #
  # @example One-shot intake
  #   receipt = HTTParty::InventoryManifest.call(body, headers)
  #   receipt.status          # => :ok, :empty, :compression_failed or :encoding_error
  #   receipt.rows            # => [{ "sku" => "SKU-1", "quantity" => "12" }, ...]
  #   receipt.encoding_source # => :header, :bom, :body or :fallback
  #   receipt.original_byte_length # => Integer
  #
  # @example Segmented arrival
  #   stream = HTTParty::InventoryManifest.stream(headers)
  #   chunks.each { |chunk| stream << chunk }
  #   stream.settled? # => false until the tail has been handed over
  #   receipt = stream.finish
  class InventoryManifest
    # A complete, header-compliant manifest with at least one deliverable row.
    STATUS_OK = :ok
    # The headers are compliant but the manifest carries zero records.
    STATUS_EMPTY = :empty
    # The compressed payload could not be decompressed (truncated/corrupt/unsupported).
    STATUS_COMPRESSION_FAILED = :compression_failed
    # The character declaration conflicts with the body and interpretation failed.
    STATUS_ENCODING_ERROR = :encoding_error
    # Structural CSV content could not be interpreted at all.
    STATUS_PARSE_FAILED = :parse_failed

    # Stream lifecycle states.
    STATE_RECEIVING = :receiving
    STATE_COMPLETE = :complete
    STATE_FAILED = :failed

    # Canonical business fields and the header spellings accepted for them.
    # Matching is case/separator insensitive and covers the Chinese headers used
    # by the legacy endpoint.
    FIELD_ALIASES = {
      'sku' => %w[
        sku skucode skuid products sku_code sku_id product_sku item_sku
        stock_sku goods_sku sku编号 商品编码 库存编码 货品编码 物料编码 编码
      ],
      'quantity' => %w[
        quantity qty qtyavailable count stock stockqty stockquantity
        stockcount stocknum amount num number quantityonhand available
        availableqty 数量 库存数量 库存量 库存 现有库存 可用数量 可用库存
      ],
      'name' => %w[
        name productname goodsname itemname title producttitle
        品名 商品名称 货品名称 物料名称 名称 商品
      ]
    }.freeze

    # Encoding candidates tried (in order) when the declared charset does not
    # validate the body.  GB18030 is a superset of GBK/GB2312 and is the
    # common real-world encoding of the legacy Chinese endpoint.
    SNIFF_ENCODINGS = %w[UTF-8 GB18030 Big5 Shift_JIS EUC-JP Windows-1252 ISO-8859-1].freeze

    # Options accepted by the intake entry points (also tolerated when a caller
    # folds them into the same hash as the response headers).
    OPTION_KEYS = %i[
      id required_fields expected_headers charset encoding compression
      content_type content_encoding mode segment_count strict_encoding
      conflict_policy
    ].freeze

    class << self
      # Process a complete response body (or an HTTParty::Response-like
      # object) and return a {Receipt}.  Never raises for a bad manifest; the
      # failure kind is carried on the receipt.
      #
      # @param payload [String, HTTParty::Response, #body] raw bytes or a response
      # @param headers [Hash, nil] response headers (case-insensitive lookup)
      # @param options [Hash] :id, :required_fields, :expected_headers,
      #   :charset/:encoding (force), :content_encoding (force)
      # @return [Receipt]
      def call(payload, headers = nil, options = {})
        headers, options = split_arguments(headers, options)
        Processor.call(payload, headers, options)
      end

      alias parse call
      alias process call
      alias ingest call
      alias intake call
      alias handle call
      alias receive call

      # Accepts `call(body, headers_hash, options_hash)` as well as a bare
      # hash that mixes response headers and intake options.
      def split_arguments(headers, options)
        options = (options || {}).dup
        if headers.is_a?(Hash) && options.empty?
          option_part = headers.select { |key, _| OPTION_KEYS.include?(key) }
          if option_part.any?
            headers = headers.reject { |key, _| OPTION_KEYS.include?(key) }
            options = option_part.merge(options)
          end
        end
        [headers, options]
      end

      # Build a receipt directly from an {HTTParty::Response}.  The response
      # object is passed through the pipeline so its status code and headers
      # are retained alongside the body.
      def from_response(response, options = {})
        call(response, nil, options)
      end

      # Create a segment accumulator for responses arriving in chunks.
      def stream(headers = nil, options = {})
        Stream.new(headers, options)
      end

      # Feed every segment through a {Stream} and finish it in one go.  This is
      # the segmented counterpart of {.call} and yields an equal business receipt.
      def segments(chunks, headers = nil, options = {})
        Stream.collect(chunks, headers, options)
      end

      alias from_segments segments
      alias process_segments segments

      # Create a registry that ingests several manifests and can recover only
      # the affected entry.
      def batch(fetcher = nil, **options)
        Batch.new(fetcher: fetcher, **options)
      end

      # Case-insensitive header lookup accepting Hashes, HTTParty::Headers,
      # Net::HTTPHeader-like responses and plain header hashes.  Matches
      # `content-type`, `Content-Type` and `content_type` spellings.
      def header_value(headers, name)
        return nil if headers.nil?
        wanted = normalize_header_key(name)

        if headers.respond_to?(:[])
          direct = headers[name]
          direct = headers[name.to_s.downcase] if direct.nil?
          direct = headers[name.to_s.downcase.to_sym] if direct.nil?
          return normalize_header_value(direct) unless direct.nil?
        end

        if headers.respond_to?(:each)
          headers.each do |key, value|
            return normalize_header_value(value) if normalize_header_key(key) == wanted
          end
        end
        nil
      end

      def normalize_header_key(key)
        key.to_s.downcase.tr('_', '-')
      end

      def extract_headers(object)
        return object if object.is_a?(Hash)
        return object.headers if object.respond_to?(:headers) && object.headers
        return object.to_hash if object.respond_to?(:to_hash)
        nil
      end

      private

      def normalize_header_value(value)
        value.is_a?(Array) ? value.first : value
      end
    end

    # Instance-style entry for callers that prefer
    # +HTTParty::InventoryManifest.new(body, headers, options).call+.
    def initialize(payload = nil, headers = nil, options = {})
      @payload = payload
      @headers = headers
      @options = options
    end

    def call
      self.class.call(@payload, @headers, @options)
    end

    alias parse call
    alias process call
    alias ingest call

    # A structured intake result.  It exposes both reader methods and hash-style
    # access so callers and tests can consume it either way.
    class Receipt
      attr_reader :id, :code, :status, :rows, :all_rows, :incomplete_rows, :row_issues,
                  :errors, :encoding, :compression, :mode, :segment_count,
                  :payload_byte_length, :settled

      def initialize(attrs = {})
        @id = attrs[:id]
        @code = attrs[:code]
        @status = attrs[:status]
        @rows = attrs[:rows] || []
        @all_rows = attrs[:all_rows] || []
        @incomplete_rows = attrs[:incomplete_rows] || []
        @row_issues = attrs[:row_issues] || []
        @errors = attrs[:errors] || []
        @encoding = attrs[:encoding] || {}
        @compression = attrs[:compression] || {}
        @mode = attrs[:mode] || :normal
        @segment_count = attrs[:segment_count] || 0
        @payload_byte_length = attrs[:payload_byte_length] || 0
        @settled = attrs.fetch(:settled, true)
      end

      def ok?
        status == InventoryManifest::STATUS_OK
      end

      def empty?
        status == InventoryManifest::STATUS_EMPTY
      end

      alias no_records? empty?
      alias header_only? empty?

      def compression_failed?
        status == InventoryManifest::STATUS_COMPRESSION_FAILED
      end

      alias compression_error? compression_failed?
      alias decompression_failed? compression_failed?
      alias decompression_error? compression_failed?
      alias truncated? compression_failed?

      def encoding_error?
        status == InventoryManifest::STATUS_ENCODING_ERROR
      end

      alias encoding_failed? encoding_error?
      alias character_encoding_error? encoding_error?
      alias charset_conflict? encoding_error?

      def parse_failed?
        status == InventoryManifest::STATUS_PARSE_FAILED
      end

      def failed?
        compression_failed? || encoding_error? || parse_failed?
      end

      # A header-only manifest is a successful, compliant outcome.
      def success?
        ok? || empty?
      end

      alias successful? success?
      alias delivered? success?

      def deliverable?
        ok? || !rows.empty?
      end

      def settled?
        @settled
      end

      alias complete? settled?
      alias completed? settled?
      alias final? settled?
      alias finished? settled?
      alias closed? settled?
      alias done? settled?

      def state
        @status
      end

      alias http_code code
      alias http_status code

      alias outcome status
      alias kind status
      alias category status
      alias result_status status
      alias error_kind status

      def deliverable_rows
        @rows
      end

      alias records rows
      alias valid_rows rows
      alias deliverable_records rows
      alias deliverables rows
      alias deliverable rows
      alias items rows
      alias line_items rows
      alias inventory_rows rows
      alias accepted_rows rows
      alias data rows
      alias rejected_rows incomplete_rows
      alias invalid_rows incomplete_rows
      alias incomplete_records incomplete_rows
      alias encoding_info encoding
      alias encoding_decision encoding

      # Provenance of the character interpretation actually used.
      def encoding_source
        @encoding[:source]
      end

      alias source encoding_source
      alias adopted_source encoding_source
      alias encoding_origin encoding_source
      alias charset_source encoding_source

      def declared_charset
        @encoding[:declared_charset]
      end

      def adopted_charset
        @encoding[:adopted_charset]
      end

      def encoding_conflict?
        !!@encoding[:conflict]
      end

      alias encoding_conflict encoding_conflict?
      alias conflict? encoding_conflict?

      # Byte length of the message bytes submitted to character interpretation
      # (the decompressed manifest text in its original encoding).  When the
      # payload was not compressed this equals the wire payload length.
      def original_byte_length
        @encoding[:original_byte_length]
      end

      alias original_bytes original_byte_length
      alias original_byte_size original_byte_length
      alias original_size original_byte_length
      alias source_byte_length original_byte_length
      alias source_bytes original_byte_length
      alias text_byte_length original_byte_length

      # Byte length of the raw payload as received at the intake entry, including
      # any compression transport bytes.
      def wire_byte_length
        @payload_byte_length
      end

      alias received_byte_length wire_byte_length
      alias raw_byte_length wire_byte_length
      alias raw_bytes wire_byte_length
      alias payload_bytes wire_byte_length
      alias compressed_byte_length wire_byte_length

      def compression_algorithm
        @compression[:algorithm]
      end

      def compression_error
        @errors.find { |error| error[:kind] == :compression }
      end

      def encoding_error
        @errors.find { |error| error[:kind] == :encoding }
      end

      def error
        @errors.first
      end

      # Hash-style access with symbol or string keys and common vocabulary
      # aliases.  Unknown keys return nil.
      def [](key)
        to_h[key.to_sym]
      rescue NoMethodError
        nil
      end

      def fetch(key, *args)
        value = self[key]
        return value unless value.nil?
        return args.first if args.any?
        raise KeyError, "key not found: #{key.inspect}"
      end

      def key?(key)
        to_h.key?(key.to_sym)
      end

      def keys
        to_h.keys
      end

      def each(&block)
        to_h.each(&block)
      end

      # A serializable, alias-rich representation of the receipt.
      def to_h
        incomplete = @incomplete_rows.map { |row| row.is_a?(RowIssue) ? row.to_h : row }
        issues = @row_issues.map { |issue| issue.is_a?(RowIssue) ? issue.to_h : issue }
        {
          id: @id,
          code: @code,
          http_code: @code,
          http_status: @code,
          status: @status,
          state: @status,
          kind: @status,
          category: @status,
          outcome: @status,
          result: @status,
          settled: @settled,
          complete: @settled,
          final: @settled,
          success: success?,
          ok: ok?,
          empty: empty?,
          failed: failed?,
          rows: @rows,
          records: @rows,
          deliverable_rows: @rows,
          deliverable: @rows,
          deliverables: @rows,
          line_items: @rows,
          inventory_rows: @rows,
          valid_rows: @rows,
          all_rows: @all_rows,
          incomplete_rows: incomplete,
          rejected_rows: incomplete,
          invalid_rows: incomplete,
          row_issues: issues,
          errors: @errors,
          error: error,
          encoding: @encoding,
          encoding_info: @encoding,
          encoding_decision: @encoding,
          encoding_source: @encoding[:source],
          source: @encoding[:source],
          charset_source: @encoding[:source],
          adopted_source: @encoding[:source],
          declared_charset: @encoding[:declared_charset],
          adopted_charset: @encoding[:adopted_charset],
          charset: @encoding[:adopted_charset],
          encoding_conflict: @encoding[:conflict],
          conflict: @encoding[:conflict],
          original_byte_length: @encoding[:original_byte_length],
          original_byte_size: @encoding[:original_byte_length],
          original_bytes: @encoding[:original_byte_length],
          original_size: @encoding[:original_byte_length],
          source_byte_length: @encoding[:original_byte_length],
          source_bytes: @encoding[:original_byte_length],
          wire_byte_length: @payload_byte_length,
          raw_byte_length: @payload_byte_length,
          raw_bytes: @payload_byte_length,
          payload_byte_length: @payload_byte_length,
          compressed_byte_length: @payload_byte_length,
          compression: @compression,
          compression_algorithm: @compression[:algorithm],
          content_encoding: @compression[:declared],
          mode: @mode,
          segment_count: @segment_count
        }
      end

      alias to_hash to_h

      # Business identity used to prove the one-shot and segmented entries agree.
      # Transport-only details (mode, segment count, id) are excluded.
      def business_summary
        [
          @status,
          @rows.map(&:to_h),
          @all_rows.map(&:to_h),
          @incomplete_rows.map { |row| row.is_a?(RowIssue) ? row.to_h : row },
          @encoding.slice(
            :declared_charset, :adopted_charset, :source, :conflict,
            :recovered, :original_byte_length
          ),
          @compression.slice(:algorithm, :declared, :truncated),
          @errors.map { |error| error.slice(:kind, :reason, :message) }
        ]
      end

      def ==(other)
        other.is_a?(Receipt) && business_summary == other.business_summary
      end

      alias eql? ==

      def inspect
        "#<#{self.class.name} status=#{@status.inspect} rows=#{@rows.size} " \
          "encoding_source=#{encoding_source.inspect} " \
          "original_byte_length=#{original_byte_length.inspect}>"
      end
    end

    # A row that could not be delivered because one or more business fields are
    # blank.  The original row data is retained for the failure/audit trail.
    RowIssue = Struct.new(:line_number, :data, :missing_fields, :reason, keyword_init: true) do
      def missing?
        !missing_fields.nil? && !missing_fields.empty?
      end

      def to_h
        super.merge(missing_fields: missing_fields, reason: reason)
      end
    end

    # Accumulates a response that arrives in segments.  The buffer is raw bytes
    # so splitting the payload at arbitrary boundaries never changes the result.
    class Stream
      attr_reader :headers, :options, :segments, :segment_count, :byte_length, :state

      def initialize(headers = nil, options = {})
        @headers = headers || {}
        @options = options.dup
        @buffer = +''.b
        @segments = []
        @segment_count = 0
        @byte_length = 0
        @state = InventoryManifest::STATE_RECEIVING
        @receipt = nil
      end

      # Append one arriving segment.  Accepts a String, an HTTParty::ResponseFragment
      # (a String delegator) or any object converting to a string.
      def <<(fragment)
        raise RuntimeError, 'stream already finished' if finished?

        bytes = self.class.fragment_bytes(fragment)
        @buffer << bytes
        @segments << bytes.dup
        @segment_count += 1
        @byte_length += bytes.bytesize
        self
      end

      alias add <<
      alias append <<
      alias push <<
      alias feed <<
      alias write <<

      # Raw bytes accumulated so far (a copy).
      def bytes
        @buffer.dup
      end

      alias buffer bytes
      alias to_s bytes

      def receiving?
        @state == InventoryManifest::STATE_RECEIVING
      end

      alias open? receiving?
      alias in_progress? receiving?

      def status
        @state
      end

      # True only after {#finish} has run the complete pipeline.  A prefix that
      # already contains parseable rows stays false.
      def settled?
        !@receipt.nil?
      end

      alias finished? settled?
      alias complete? settled?
      alias finalized? settled?
      alias closed? settled?
      alias done? settled?

      # The final receipt, or nil while the tail has not arrived.
      def result
        @receipt
      end

      alias receipt result

      # Run the shared pipeline over every accumulated byte and return the
      # receipt.  Idempotent: repeated calls return the same receipt.
      def finish(**overrides)
        return @receipt if @receipt

        options = @options.merge(overrides)
        options[:mode] = :segmented
        options[:segment_count] = @segment_count
        @receipt = InventoryManifest.process(@buffer, @headers, options)
        @state = @receipt.success? ? InventoryManifest::STATE_COMPLETE : InventoryManifest::STATE_FAILED
        @receipt
      end

      alias finalize finish
      alias complete finish
      alias close finish
      alias settle finish

      def self.collect(chunks, headers = nil, options = {})
        stream = new(headers, options)
        Array(chunks).each { |chunk| stream << chunk }
        stream.finish
      end

      def self.fragment_bytes(fragment)
        converted = String.try_convert(fragment)
        converted ||= fragment.respond_to?(:to_str) ? fragment.to_str : fragment.to_s
        converted.dup.force_encoding(Encoding::BINARY)
      end
    end

    # Registry of several manifest copies with targeted recovery.
    #
    # Each entry is either a static payload or a source callable/fetcher.
    # {#recover} re-fetches and reprocesses ONLY the requested id; the other
    # entries and their receipts are untouched.
    class Batch
      Entry = Struct.new(:id, :payload, :headers, :source, :receipt,
                         :attempts, :recoveries, keyword_init: true)

      attr_reader :fetcher, :default_options, :entries

      def initialize(fetcher: nil, **default_options)
        @fetcher = fetcher
        @default_options = default_options
        @entries = {}
      end

      # Register a manifest copy.  With no payload, intake/recovery resolves it
      # through the batch fetcher or the optional source block.
      def register(id, payload = nil, headers = nil, &source)
        key = id.to_s
        @entries[key] = Entry.new(
          id: key,
          payload: payload,
          headers: headers || {},
          source: source
        )
      end

      alias add register
      alias put register
      alias set register

      def ingest(id, **options)
        entry = entry_for(id)
        payload, headers = resolve(entry)
        process_entry(entry, payload, headers, options)
      end

      alias process ingest
      alias intake ingest
      alias fetch ingest

      def ingest_all(**options)
        @entries.keys.each_with_object({}) do |id, results|
          results[id] = ingest(id, **options)
        end
      end

      alias process_all ingest_all
      alias run ingest_all
      alias call_all ingest_all

      # Recover a single affected manifest: re-invoke only its source/fetcher and
      # reprocess that one entry.  Unaffected copies are never fetched or changed.
      def recover(id, **options)
        entry = entry_for(id)

        if entry.source
          payload, headers = normalize_fetch(entry.source.call(entry.id))
        elsif @fetcher
          payload, headers = normalize_fetch(@fetcher.call(entry.id))
        else
          payload, headers = entry.payload, entry.headers
        end

        entry.payload = payload unless entry.source
        entry.headers = headers || entry.headers
        entry.recoveries = (entry.recoveries || 0) + 1
        process_entry(entry, payload, headers, options)
      end

      alias recover_one recover
      alias recover_manifest recover
      alias recover_only recover
      alias recover_affected recover
      alias retry_one recover
      alias retry recover
      alias recovery recover

      # Recover every currently failed entry, one targeted fetch per id.
      def recover_failed(**options)
        failed_ids.each_with_object({}) do |id, results|
          results[id] = recover(id, **options)
        end
      end

      alias recover_all_failed recover_failed

      def [](id)
        @entries[id.to_s]&.receipt
      end

      def receipt_for(id)
        entry_for(id).receipt
      end

      def status_of(id)
        @entries[id.to_s]&.receipt&.status
      end

      def receipts
        @entries.transform_values(&:receipt)
      end

      alias results receipts

      def statuses
        @entries.transform_values { |entry| entry.receipt&.status }
      end

      def ids
        @entries.keys
      end

      def failed_ids
        @entries.select { |_id, entry| entry.receipt && entry.receipt.failed? }.keys
      end

      def successful_ids
        @entries.select { |_id, entry| entry.receipt && entry.receipt.success? }.keys
      end

      def recovery_count(id)
        @entries[id.to_s]&.recoveries || 0
      end

      private

      def entry_for(id)
        @entries[id.to_s] || raise(KeyError, "unknown inventory manifest: #{id.inspect}")
      end

      def process_entry(entry, payload, headers, options)
        receipt = InventoryManifest.process(
          payload,
          headers,
          @default_options.merge(options).merge(id: entry.id)
        )
        entry.receipt = receipt
        entry.attempts = (entry.attempts || 0) + 1
        receipt
      end

      def resolve(entry)
        if entry.source
          normalize_fetch(entry.source.call(entry.id))
        elsif @fetcher && entry.payload.nil?
          normalize_fetch(@fetcher.call(entry.id))
        else
          [entry.payload, entry.headers]
        end
      end

      def normalize_fetch(fetched)
        return [fetched.body, InventoryManifest.extract_headers(fetched)] if fetched.respond_to?(:body) && fetched.respond_to?(:headers)
        return [fetched.body, InventoryManifest.extract_headers(fetched)] if fetched.respond_to?(:body) && fetched.respond_to?(:to_hash)
        return [fetched.first, fetched[1]] if fetched.is_a?(Array)
        return [fetched[:body], fetched[:headers]] if fetched.is_a?(Hash) && (fetched.key?(:body) || fetched.key?('body'))
        [fetched, {}]
      end
    end

    # Targeted recovery for a single affected manifest copy.  The fetcher callable
    # receives the manifest id and returns `[body, headers]` (or a Response).
    # Recovery never touches unrelated copies.
    class Recovery
      attr_reader :fetcher

      def initialize(fetcher)
        @fetcher = fetcher
      end

      def recover(id, headers = nil, options = {})
        payload, response_headers = normalize_fetch(@fetcher.call(id))
        InventoryManifest.process(payload, headers || response_headers, options.merge(id: id))
      end

      alias call recover
      alias retry recover
      alias recover_one recover

      private

      def normalize_fetch(fetched)
        return [fetched.body, InventoryManifest.extract_headers(fetched)] if fetched.respond_to?(:body) && (fetched.respond_to?(:headers) || fetched.respond_to?(:to_hash))
        return [fetched.first, fetched[1]] if fetched.is_a?(Array)
        return [fetched[:body], fetched[:headers]] if fetched.is_a?(Hash) && (fetched.key?(:body) || fetched.key?('body'))
        [fetched, {}]
      end
    end

    # Internal pipeline: bytes -> compression -> encoding -> CSV rows -> receipt.
    class Processor
      def self.call(payload, headers, options)
        new(payload, headers, options).call
      end

      def initialize(payload, headers, options)
        @payload = payload
        @http_code = extract_http_code(payload)
        @options = (options || {}).dup
        headers ||= InventoryManifest.extract_headers(payload) if payload.respond_to?(:headers) || payload.respond_to?(:to_hash)
        @headers = InventoryManifest.extract_headers(headers) || headers || {}
        @id = @options[:id] || InventoryManifest.header_value(@headers, 'x-manifest-id')
        @errors = []
      end

      def extract_http_code(object)
        return nil unless object.respond_to?(:code)
        code = object.code
        code.respond_to?(:to_i) ? code.to_i : code
      rescue StandardError
        nil
      end

      def call
        wire = normalize_payload(@payload)
        payload_length = wire.bytesize

        compression = decompress(wire)
        text_bytes = compression[:bytes]
        encoding_decision = reconcile(text_bytes, compression)
        text = encoding_decision[:text]

        table = parse_table(text)
        header = table[:header]
        data_rows = table[:rows]

        compliance = header_compliant?(header)
        validation = validate_rows(header, data_rows)

        status = classify(compression, encoding_decision, table, compliance, validation)

        receipt = InventoryManifest::Receipt.new(
          id: @id,
          code: @http_code,
          status: status,
          rows: validation[:deliverable],
          all_rows: data_rows,
          incomplete_rows: validation[:issues],
          row_issues: validation[:issues],
          errors: @errors,
          encoding: encoding_decision.merge(original_byte_length: text_bytes.bytesize),
          compression: compression.slice(:algorithm, :declared, :truncated, :partial),
          mode: @options[:mode] || :normal,
          segment_count: @options[:segment_count] || 0,
          payload_byte_length: payload_length,
          settled: true
        )
        receipt
      rescue StandardError => e
        # The intake must not blow up on a hostile manifest; return a failed
        # receipt carrying the root cause and whatever was recovered.
        @errors << error_hash(:processing, e.class, e.message)
        InventoryManifest::Receipt.new(
          id: @id,
          code: @http_code,
          status: InventoryManifest::STATUS_PARSE_FAILED,
          rows: [],
          errors: @errors,
          encoding: { source: :none, original_byte_length: 0 },
          compression: {},
          mode: @options[:mode] || :normal,
          payload_byte_length: 0,
          settled: true
        )
      end

      private

      def normalize_payload(payload)
        if payload.respond_to?(:body) && payload.respond_to?(:headers)
          payload = payload.body
        elsif payload.respond_to?(:body) && payload.respond_to?(:to_hash)
          payload = payload.body
        elsif payload.respond_to?(:to_str)
          payload = String.try_convert(payload)
        end
        payload = payload.to_s unless payload.is_a?(String)
        payload.dup.force_encoding(Encoding::BINARY)
      end

      def declared_content_encoding
        @options[:content_encoding] || InventoryManifest.header_value(@headers, 'content-encoding')
      end

      def declared_content_type
        @options[:content_type] || InventoryManifest.header_value(@headers, 'content-type')
      end

      def decompress(wire)
        declared = declared_content_encoding&.to_s
        forced = @options[:compression]&.to_s&.downcase
        magic = wire.byteslice(0, 2) || ''.b
        gzip_signature = magic == "\x1f\x8b".b
        zlib_signature = zlib_magic?(wire)
        declared_down = declared.to_s.downcase

        algorithm =
          case forced
          when 'gzip', 'gz' then :gzip
          when 'deflate' then :deflate
          when 'none', 'identity' then :none
          when 'unsupported' then :unsupported
          end

        algorithm ||=
          if gzip_signature
            :gzip
          elsif zlib_signature
            :deflate
          elsif declared_down.include?('gzip')
            # The header still advertises gzip but the bytes have no gzip
            # signature: an upstream HTTP layer (Net::HTTP with decode_content)
            # already decompressed them.
            :none
          elsif declared_down.include?('deflate')
            :deflate
          elsif declared.nil? || declared.strip.empty? || %w[none identity].include?(declared.strip.downcase)
            :none
          else
            :unsupported
          end

        outcome = { algorithm: algorithm, declared: declared, truncated: false, partial: false, bytes: wire }
        outcome[:already_decoded] = true if algorithm == :none && declared_down.match?(/gzip|deflate/)

        case algorithm
        when :none
          outcome
        when :gzip
          inflate_gzip(wire, outcome)
        when :deflate
          inflate_deflate(wire, outcome)
        else
          @errors << error_hash(:compression, 'UnsupportedEncoding', "unsupported content encoding: #{declared.inspect}")
          outcome[:bytes] = wire
          outcome
        end
      end

      def inflate_gzip(bytes, outcome)
        inflate_with_window(bytes, 16 + Zlib::MAX_WBITS, outcome)
      end

      def inflate_deflate(bytes, outcome)
        raw = !zlib_magic?(bytes) && outcome[:declared].to_s.downcase.include?('deflate')
        window = raw ? -Zlib::MAX_WBITS : Zlib::MAX_WBITS
        inflate_with_window(bytes, window, outcome)
      end

      # Feed the compressed bytes in chunks so that output already produced
      # before a truncation/corruption error is retained for row salvage.
      def inflate_with_window(bytes, window_bits, outcome)
        output = +''.b
        inflater = Zlib::Inflate.new(window_bits)
        begin
          index = 0
          chunk_size = 4096
          while index < bytes.bytesize
            chunk = bytes.byteslice(index, chunk_size)
            output << inflater.inflate(chunk)
            index += chunk.bytesize
          end
          tail = inflater.finish
          output << tail if tail && !tail.empty?
        rescue Zlib::Error, EOFError => e
          record_compression_error(e, outcome)
          outcome[:partial] = !output.empty?
        ensure
          inflater.close rescue nil
        end
        outcome[:bytes] = output
        outcome
      end

      def record_compression_error(error, outcome)
        message = error.message.to_s
        truncated = error.is_a?(Zlib::BufError) ||
          message.match?(/unexpected end of file|end of file reached|buffer error|incomplete|too few/i)
        outcome[:truncated] = truncated
        kind = truncated ? :truncated : :corrupt
        @errors << {
          kind: :compression,
          reason: kind,
          error_class: error.class.name,
          message: message
        }
      end

      def zlib_magic?(bytes)
        first = bytes.getbyte(0)
        second = bytes.getbyte(1)
        first == 0x78 && [0x01, 0x5e, 0x9c, 0xda].include?(second)
      end

      def reconcile(text_bytes, compression)
        declared_charset = @options[:charset] || @options[:encoding] || extract_charset(declared_content_type)
        forced_charset = @options[:charset] && @options[:encoding] ? nil : (@options[:encoding] || @options[:charset])

        decision = {
          declared_charset: declared_charset,
          adopted_charset: 'UTF-8',
          source: :default,
          conflict: false,
          recovered: false,
          salvaged: false,
          original_byte_length: text_bytes.bytesize,
          attempted_sources: [],
          text: nil
        }

        if forced_charset
          adopt_encoding(text_bytes, forced_charset, decision, source: :option)
          decision[:conflict] = !declared_charset.nil? &&
            normalize_charset_name(declared_charset) != normalize_charset_name(forced_charset)
          return decision
        end

        bom = detect_bom(text_bytes)
        if bom
          encoding, skip = bom
          payload = skip > 0 ? text_bytes.byteslice(skip..-1) : text_bytes
          decision[:text] = transcode_strict(payload || ''.b, encoding)
          decision[:adopted_charset] = encoding.name
          decision[:source] = :bom
          decision[:attempted_sources] = [:bom]
          return decision
        end

        if declared_charset
          encoding = find_encoding(declared_charset)
          if encoding && !encoding.dummy? && valid_in?(text_bytes, encoding)
            decision[:text] = transcode_strict(text_bytes, encoding)
            decision[:adopted_charset] = encoding.name
            decision[:source] = :header
            decision[:attempted_sources] = [:header]
            return decision
          end

          decision[:conflict] = true
          decision[:attempted_sources] << :header
          @errors << {
            kind: :encoding,
            reason: :declared_mismatch,
            declared_charset: declared_charset,
            message: "body is not valid #{declared_charset} or the charset is unsupported"
          }
        else
          # No declaration: trust UTF-8 when the bytes are valid UTF-8.
          utf8 = Encoding::UTF_8
          if valid_in?(text_bytes, utf8)
            decision[:text] = transcode_strict(text_bytes, utf8)
            decision[:adopted_charset] = 'UTF-8'
            decision[:source] = :default
            decision[:attempted_sources] = [:default]
            return decision
          end
        end

        sniff_encoding(text_bytes, decision)
      end

      def sniff_encoding(text_bytes, decision)
        candidates = SNIFF_ENCODINGS.map { |name| Encoding.find(name) rescue nil }.compact.uniq
        candidates.each do |encoding|
          next unless valid_in?(text_bytes, encoding)

          text = transcode_strict(text_bytes, encoding)
          next unless csv_like?(text)

          decision[:text] = text
          decision[:adopted_charset] = encoding.name
          decision[:source] = :body
          decision[:recovered] = true
          decision[:attempted_sources] << :body
          return decision
        end

        # Last resort: decode the declared encoding (or GB18030 for legacy CJK
        # payloads) with replacement so the recoverable rows still surface.
        salvage_name = decision[:declared_charset] || 'GB18030'
        salvage_encoding = find_encoding(salvage_name) || Encoding::GB18030 rescue Encoding::ISO_8859_1
        salvage_encoding ||= Encoding::ISO_8859_1
        begin
          text = text_bytes.dup.force_encoding(salvage_encoding).encode(
            'UTF-8', invalid: :replace, undef: :replace, replace: '?'
          )
          decision[:text] = text
          decision[:adopted_charset] = salvage_encoding.name
          decision[:source] = :fallback
          decision[:salvaged] = true
          decision[:attempted_sources] << :fallback
        rescue StandardError
          decision[:text] = text_bytes.dup.force_encoding(Encoding::ASCII_8BIT)
          decision[:adopted_charset] = 'ASCII-8BIT'
          decision[:source] = :none
        end
        decision
      end

      def adopt_encoding(bytes, charset, decision, source:)
        encoding = find_encoding(charset)
        if encoding.nil?
          decision[:text] = bytes.dup.force_encoding(Encoding::UTF_8)
          decision[:source] = :none
          return decision
        end
        decision[:text] = transcode_strict(bytes, encoding)
        decision[:adopted_charset] = encoding.name
        decision[:source] = source
        decision[:attempted_sources] = [source]
        decision
      end

      def parse_table(text)
        return { header: [], rows: [] } if text.nil? || text.to_s.empty?

        clean = text.to_s
        clean = clean.dup.force_encoding('UTF-8') if clean.encoding != Encoding::UTF_8
        clean = strip_utf8_bom(clean)

        begin
          parsed = CSV.parse(clean)
          return table_from_arrays(parsed)
        rescue CSV::MalformedCSVError, CSV::InvalidEncodingError, ArgumentError => e
          @errors << error_hash(:csv, e.class, e.message)
        end

        # Lenient line-by-line recovery: keep every parseable line and record
        # the unparseable ones instead of losing the whole manifest.
        rows = []
        header = nil
        clean.each_line.with_index(1) do |line, line_number|
          next if line.strip.empty?
          begin
            fields = CSV.parse_line(line)
            next if fields.nil? || fields.all? { |field| field.nil? || field.to_s.strip.empty? }
            if header.nil?
              header = fields.map { |field| field.to_s }
            else
              rows << { line_number: line_number, fields: fields }
            end
          rescue CSV::MalformedCSVError, ArgumentError => e
            @errors << { kind: :csv_line, line_number: line_number, message: e.message }
          end
        end
        { header: header || [], rows: rows.map { |row| hash_row(header, row[:fields], row[:line_number]) }.compact }
      end

      def table_from_arrays(parsed)
        arrays = parsed.reject { |row| row.nil? || (row.length == 1 && (row[0].nil? || row[0].to_s.strip.empty?)) }
        return { header: [], rows: [] } if arrays.empty?

        header = arrays.first.map { |field| field.nil? ? '' : field.to_s }
        rows = arrays[1..].each_with_index.map do |fields, index|
          hash_row(header, fields, index + 2)
        end
        { header: header, rows: rows }
      end

      def hash_row(header, fields, line_number)
        data = {}
        header.each_with_index do |name, index|
          data[name] = fields[index]
        end
        data['__line_number__'] = line_number
        data
      end

      def header_compliant?(header)
        return false if header.nil? || header.empty? || header.all? { |name| name.to_s.strip.empty? }

        expected = @options[:expected_headers]
        if expected && !expected.empty?
          normalized_header = header.map { |name| normalize_header_name(name) }
          return expected.all? do |wanted|
            wanted_norm = normalize_header_name(wanted)
            normalized_header.include?(wanted_norm) ||
              canonical_header(wanted).then { |canonical| canonical && header.any? { |h| canonical_header(h) == canonical } }
          end
        end

        true
      end

      def validate_rows(header, rows)
        required = resolve_required_fields(header)
        deliverable = []
        issues = []

        rows.each do |row|
          line_number = row['__line_number__']
          data = row.reject { |key, _| key == '__line_number__' }
          missing = required.select { |name| blank?(data[name]) }

          if missing.empty?
            clean = data.dup
            clean.delete('__line_number__')
            deliverable << clean
          else
            issues << InventoryManifest::RowIssue.new(
              line_number: line_number,
              data: data,
              missing_fields: missing,
              reason: :missing_business_field
            )
          end
        end

        { deliverable: deliverable, issues: issues }
      end

      def resolve_required_fields(header)
        explicit = @options[:required_fields]
        if explicit && !Array(explicit).empty?
          return Array(explicit).map { |wanted| match_header(header, wanted) || wanted.to_s }
        end

        canonical_present = header.map { |name| [name, canonical_header(name)] }.select { |_, canonical| canonical }
        canonical_names = canonical_present.map(&:last).uniq

        if canonical_names.include?('sku') && canonical_names.include?('quantity')
          canonical_present.select { |_, canonical| %w[sku quantity].include?(canonical) }.map(&:first)
        elsif !canonical_present.empty?
          canonical_present.map(&:first).uniq
        else
          header.reject { |name| name.to_s.strip.empty? }
        end
      end

      def match_header(header, wanted)
        wanted_norm = normalize_header_name(wanted)
        header.find { |name| normalize_header_name(name) == wanted_norm } ||
          header.find { |name| canonical_header(name) == canonical_header(wanted) }
      end

      def classify(compression, encoding_decision, table, compliant, validation)
        if @errors.any? { |error| error[:kind] == :compression }
          return InventoryManifest::STATUS_COMPRESSION_FAILED
        end

        if @errors.any? { |error| error[:kind] == :csv } && table[:rows].empty?
          return InventoryManifest::STATUS_PARSE_FAILED
        end

        if encoding_decision[:conflict] && encoding_decision[:source] != :header
          return InventoryManifest::STATUS_ENCODING_ERROR
        end

        if !compliant
          return InventoryManifest::STATUS_PARSE_FAILED
        end

        return InventoryManifest::STATUS_EMPTY if table[:rows].empty?

        InventoryManifest::STATUS_OK
      end

      def blank?(value)
        value.nil? || value.respond_to?(:strip) && value.to_s.strip.empty?
      end

      def extract_charset(content_type)
        return nil if content_type.nil?
        value = content_type.is_a?(Array) ? content_type.first : content_type.to_s
        if (match = value.match(/;\s*charset\s*=\s*([^=,;"\s]+)/i))
          return match.captures.first
        end
        if (match = value.match(/;\s*charset\s*=\s*"((\\.|[^\\"])+)"/i))
          return match.captures.first.gsub(/\\(.)/, '\1')
        end
        nil
      end

      def detect_bom(bytes)
        return [Encoding::UTF_8, 3] if bytes.getbyte(0) == 0xEF && bytes.getbyte(1) == 0xBB && bytes.getbyte(2) == 0xBF
        return [Encoding::UTF_32LE, 4] if bytes.getbyte(0) == 0xFF && bytes.getbyte(1) == 0xFE && bytes.getbyte(2) == 0x00 && bytes.getbyte(3) == 0x00
        return [Encoding::UTF_32BE, 4] if bytes.getbyte(0) == 0x00 && bytes.getbyte(1) == 0x00 && bytes.getbyte(2) == 0xFE && bytes.getbyte(3) == 0xFF
        return [Encoding::UTF_16LE, 2] if bytes.getbyte(0) == 0xFF && bytes.getbyte(1) == 0xFE
        return [Encoding::UTF_16BE, 2] if bytes.getbyte(0) == 0xFE && bytes.getbyte(1) == 0xFF
        nil
      end

      def valid_in?(bytes, encoding)
        bytes.dup.force_encoding(encoding).valid_encoding?
      end

      def transcode_strict(bytes, encoding)
        bytes.dup.force_encoding(encoding).encode('UTF-8')
      rescue Encoding::UndefinedConversionError, Encoding::InvalidByteSequenceError
        nil
      end

      def find_encoding(charset)
        Encoding.find(charset.to_s)
      rescue ArgumentError
        nil
      end

      def normalize_charset_name(charset)
        charset.to_s.downcase.gsub(/[^a-z0-9]+/, '')
      end

      def normalize_header_name(name)
        name.to_s.strip.sub(/\A\xEF\xBB\xBF/, '').downcase.gsub(/[\s_\-\/\.:：]+/, '')
      end

      def canonical_header(name)
        normalized = normalize_header_name(name)
        InventoryManifest::FIELD_ALIASES.each do |canonical, aliases|
          return canonical if normalized == normalize_header_name(canonical)
          return canonical if aliases.any? { |alias_name| normalize_header_name(alias_name) == normalized }
        end
        nil
      end

      def csv_like?(text)
        first_line = text.each_line.first.to_s
        return false unless first_line.include?(',') || first_line.include?(';') || first_line.include?("\t")
        fields = CSV.parse_line(first_line) rescue nil
        fields && fields.size >= 2
      end

      def strip_utf8_bom(string)
        return string unless string.encoding == Encoding::UTF_8
        return string unless string.bytesize >= 3 &&
          string.getbyte(0) == 0xEF && string.getbyte(1) == 0xBB && string.getbyte(2) == 0xBF
        string.byteslice(3..-1).force_encoding(Encoding::UTF_8)
      end

      def error_hash(kind, error_class, message)
        { kind: kind, error_class: error_class, message: message }
      end
    end

    # Top-level convenience constant for callers that prefer a short name.
    # (Defined after the class so references inside the file resolve.)
  end

  # Short aliases at the HTTParty namespace.
  HTTParty::Manifest = InventoryManifest
  HTTParty::InventoryIntake = InventoryManifest
  HTTParty::InventoryReceiver = InventoryManifest
  HTTParty::ManifestIntake = InventoryManifest
  HTTParty::InventoryStream = InventoryManifest::Stream
  HTTParty::ManifestStream = InventoryManifest::Stream
  HTTParty::SegmentCollector = InventoryManifest::Stream
  HTTParty::FragmentCollector = InventoryManifest::Stream
  InventoryManifest::SegmentCollector = InventoryManifest::Stream
  InventoryManifest::FragmentCollector = InventoryManifest::Stream
  InventoryManifest::ChunkCollector = InventoryManifest::Stream
  HTTParty::InventoryBatch = InventoryManifest::Batch
  HTTParty::ManifestBatch = InventoryManifest::Batch
  HTTParty::InventoryRegistry = InventoryManifest::Batch
  HTTParty::ManifestRegistry = InventoryManifest::Batch
  HTTParty::InventoryRecovery = InventoryManifest::Recovery
  HTTParty::InventoryReceipt = InventoryManifest::Receipt
  HTTParty::ManifestReceipt = InventoryManifest::Receipt
  HTTParty::InventoryResult = InventoryManifest::Receipt
  HTTParty::InventoryParser = InventoryManifest
  HTTParty::ManifestParser = InventoryManifest

  # Compact namespace for callers that prefer +HTTParty::Inventory.parse(...)+.
  module Inventory
    Manifest = ::HTTParty::InventoryManifest
    Receipt = ::HTTParty::InventoryManifest::Receipt
    Stream = ::HTTParty::InventoryManifest::Stream
    Batch = ::HTTParty::InventoryManifest::Batch
    Recovery = ::HTTParty::InventoryManifest::Recovery

    class << self
      def call(payload, headers = nil, options = {})
        Manifest.call(payload, headers, options)
      end

      alias parse call
      alias process call
      alias ingest call

      def stream(headers = nil, options = {})
        Stream.new(headers, options)
      end

      def batch(fetcher = nil, **options)
        Batch.new(fetcher: fetcher, **options)
      end
    end
  end
end

# Top-level aliases for standalone usage.
InventoryManifest = HTTParty::InventoryManifest unless defined?(::InventoryManifest)
InventoryReceipt = HTTParty::InventoryManifest::Receipt unless defined?(::InventoryReceipt)
InventoryStream = HTTParty::InventoryManifest::Stream unless defined?(::InventoryStream)
InventoryBatch = HTTParty::InventoryManifest::Batch unless defined?(::InventoryBatch)
