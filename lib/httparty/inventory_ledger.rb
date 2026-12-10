# frozen_string_literal: true

require 'csv'
require 'json'

module HTTParty
  # Reconciles inventory observations that arrive through several HTTParty
  # responses. Every observation keeps its address, response kind and original
  # fields, so a confirmed quantity can always be traced back to the exact
  # response it came from.
  #
  # Facts are keyed by shipping region, batch and item, so two regions that
  # use the same item name never share a quantity. A reported value of zero is
  # a fact; an item that a response does not mention stays unreported.
  #
  # A differing value for an item that already has a published fact is not
  # written over. It becomes a pending item that lists both values and the
  # addresses of the responses that supplied them. This is what a formal
  # resend of the same batch and coverage produces.
  #
  # An HTML maintenance page, including one returned with status 200, leaves a
  # pending take. Pending takes never overwrite published inventory. Once a
  # legitimate response with details arrives for that region, the original
  # batch number is reopened.
  class InventoryLedger
    Ledger = self

    ITEM_FIELDS = %w[
      item items sku name code id
      item_name product product_code article
    ].freeze
    QUANTITY_FIELDS = %w[
      quantity qty count amount stock on_hand onhand value balance
      inventory available
    ].freeze

    ITEM_FIELDS_TOKENS = (ITEM_FIELDS + %w[品名 名称 货号 商品 物料 货物]).freeze
    QUANTITY_FIELDS_TOKENS = (QUANTITY_FIELDS + %w[数量 库存 库存数 件数 结存]).freeze

    WRAPPER_KEYS = %w[items inventory stock data records results payload manifest].freeze

    MAINTENANCE_TEXT = /
      maintenance|maintained|under\s+maintenance|temporarily\s+unavailable|
      service\s+unavailable|down\s+for\s+maintenance|be\s+right\s+back|
      system\s+upgrade|scheduled\s+maintenance|
      维护|保养|停机|暂停服务|系统升级|升级维护|维护中
    /ix

    REVIEW_KINDS = %i[json csv xml html].freeze

    class Candidate
      attr_reader :value, :raw_value, :address, :entry_id, :response_kind,
                  :raw_fields, :received_at

      def initialize(value:, raw_value:, address:, entry_id:, response_kind:, raw_fields:, received_at:)
        @value = value
        @raw_value = raw_value
        @address = address
        @entry_id = entry_id
        @response_kind = response_kind
        @raw_fields = raw_fields
        @received_at = received_at
      end

      def to_h
        {
          value: value,
          raw_value: raw_value,
          address: address,
          entry_id: entry_id,
          response_kind: response_kind,
          raw_fields: raw_fields,
          received_at: received_at
        }
      end
    end

    class Fact
      attr_reader :region, :batch, :item, :value, :entry_id, :address,
                  :response_kind, :raw_value, :raw_fields, :confirmed_at,
                  :addresses, :entry_ids
      attr_accessor :status

      def initialize(region:, batch:, item:, candidate:, confirmed_at:)
        @region = region
        @batch = batch
        @item = item
        @value = candidate.value
        @raw_value = candidate.raw_value
        @entry_id = candidate.entry_id
        @address = candidate.address
        @response_kind = candidate.response_kind
        @raw_fields = candidate.raw_fields
        @confirmed_at = confirmed_at
        @status = :confirmed
        @addresses = [candidate.address].compact
        @entry_ids = [candidate.entry_id]
      end

      def corroborate(candidate)
        @addresses << candidate.address if candidate.address
        @addresses.compact!
        @addresses.uniq!
        @entry_ids << candidate.entry_id
        @entry_ids.uniq!
        self
      end

      def pending?
        status == :pending
      end

      def confirmed?
        status == :confirmed
      end

      def to_h
        {
          item: item,
          value: value,
          raw_value: raw_value,
          address: address,
          entry_id: entry_id,
          response_kind: response_kind,
          raw_fields: raw_fields,
          status: status,
          addresses: addresses,
          entry_ids: entry_ids,
          confirmed_at: confirmed_at
        }
      end
    end

    class PendingFact
      attr_reader :region, :batch, :item, :reason, :status

      def initialize(region:, batch:, item:, candidates:, reason:)
        @region = region
        @batch = batch
        @item = item
        @candidates = candidates
        @reason = reason
        @status = :pending
      end

      def candidates
        @candidates
      end

      alias values_candidates candidates

      def raw_values
        @candidates.map(&:raw_value)
      end

      def values
        @candidates.map(&:value)
      end

      alias quantities values
      alias reported_values values

      def addresses
        @candidates.map(&:address).compact.uniq
      end

      def entry_ids
        @candidates.map(&:entry_id).uniq
      end

      def response_kinds
        @candidates.map(&:response_kind).uniq
      end

      def add(candidate)
        return self if @candidates.any? { |existing| existing.value == candidate.value && existing.address == candidate.address }

        @candidates << candidate
        self
      end

      def pending?
        true
      end

      def confirmed?
        false
      end

      alias pending_reason reason

      def to_h
        {
          item: item,
          status: status,
          reason: reason,
          values: values,
          raw_values: raw_values,
          addresses: addresses,
          entry_ids: entry_ids,
          response_kinds: response_kinds,
          candidates: @candidates.map(&:to_h)
        }
      end
    end

    class Entry
      attr_reader :id, :region, :batch, :coverage, :address, :source,
                  :response_kind, :http_status, :headers, :body, :raw_fields,
                  :item_fields, :items, :raw_items, :received_at, :sequence,
                  :parsed, :parsed_error, :format
      attr_accessor :reopened

      def initialize(id:, region:, batch:, coverage:, address:, source:,
                     response_kind:, http_status:, headers:, body:, raw_fields:,
                     item_fields:, items:, raw_items:, received_at:, sequence:,
                     parsed:, parsed_error:, format:, formal_resend: false)
        @id = id
        @region = region
        @batch = batch
        @coverage = coverage
        @address = address
        @source = source
        @response_kind = response_kind
        @http_status = http_status
        @headers = headers
        @body = body
        @raw_fields = raw_fields
        @item_fields = item_fields
        @items = items
        @raw_items = raw_items
        @received_at = received_at
        @sequence = sequence
        @parsed = parsed
        @parsed_error = parsed_error
        @format = format
        @formal_resend = !!formal_resend
        @reopened = false
      end

      def formal_resend?
        @formal_resend
      end

      def maintenance?
        response_kind == :maintenance
      end

      def valid?
        !items.empty?
      end

      def empty?
        items.empty?
      end

      def reported_items
        items.keys
      end

      def unreported_items(expected = nil)
        return [] unless expected

        expected.map(&:to_s) - reported_items.map(&:to_s)
      end

      def fields_for(item)
        item_fields[item] || item_fields[item.to_s]
      end

      alias fields fields_for
      alias original_fields raw_fields
      alias kind response_kind
      alias status http_status
      alias url address
      alias observed_at received_at

      def raw_body
        body
      end

      def parsed_value
        parsed
      end

      alias parsed_response parsed_value

      def content_type_value
        headers.is_a?(Hash) ? headers['content-type'] || headers['Content-Type'] : nil
      end

      def field(name)
        return nil unless raw_fields.respond_to?(:[])

        raw_fields[name] || raw_fields[name.to_s]
      end

      def to_h
        {
          id: id,
          region: region,
          batch: batch,
          coverage: coverage,
          address: address,
          source: source,
          response_kind: response_kind,
          http_status: http_status,
          raw_fields: raw_fields,
          item_fields: item_fields,
          items: items,
          raw_items: raw_items,
          formal_resend: formal_resend?,
          maintenance: maintenance?,
          reopened: reopened,
          received_at: received_at
        }
      end
    end

    class Receipt
      attr_reader :region, :batch, :ledger
      alias batch_number batch

      def initialize(ledger:, region:, batch:)
        @ledger = ledger
        @region = region
        @batch = batch
      end

      def facts
        ledger.facts(region: region, batch: batch)
      end

      alias confirmed facts
      alias confirmed_facts facts
      alias published_facts facts
      alias values facts
      alias quantities facts

      def published
        ledger.published_facts(region: region, batch: batch)
      end

      def pending
        ledger.pending_facts(region: region, batch: batch)
      end

      alias pending_facts pending
      alias unresolved pending
      alias conflicts pending

      def entries
        ledger.entries(region: region, batch: batch)
      end

      alias observations entries

      def response_kinds
        entries.map(&:response_kind).uniq
      end

      alias observed_kinds response_kinds
      alias kinds response_kinds

      def addresses
        entries.map(&:address).compact.uniq
      end

      def raw_fields
        entries.map(&:raw_fields)
      end

      alias original_fields raw_fields
      alias observed_fields raw_fields

      def state
        ledger.state(region: region, batch: batch)
      end

      def status
        if pending.any?
          :pending
        elsif facts.any?
          :confirmed
        elsif state == :maintenance || state == :pending_take
          :maintenance
        else
          :empty
        end
      end

      def confirmed?
        status == :confirmed
      end

      def pending?
        pending.any?
      end

      def maintenance?
        status == :maintenance
      end

      def reopened?
        entries.any?(&:reopened)
      end

      def to_h
        {
          region: region,
          batch: batch,
          state: state,
          status: status,
          facts: facts,
          pending: pending,
          entries: entries.map(&:to_h),
          response_kinds: response_kinds,
          addresses: addresses,
          raw_fields: raw_fields,
          reopened: reopened?
        }
      end
    end

    attr_reader :observations

    def initialize
      @entries = []
      @facts = {}
      @pending_facts = {}
      @states = {}
      @pending_takes = Hash.new { |hash, key| hash[key] = [] }
      @sequence = 0
      @reopened = {}
      @observations = @entries
    end

    def self.call(payload = nil, **options)
      new.call(payload, **options)
    end

    def self.ledger
      new
    end

    def self.record(payload = nil, **options)
      new.record(payload, **options)
    end

    def self.process(payload = nil, **options)
      new.process(payload, **options)
    end

    def call(payload = nil, **options)
      record(payload, **options)
      receipt(region: required_option(options, :region).to_s,
              batch: required_option(options, :batch).to_s)
    end

    def record(payload = nil, **options)
      region = required_option(options, :region).to_s
      batch = required_option(options, :batch).to_s
      coverage = normalize_key_option(options[:coverage])
      formal_resend = options[:formal_resend] || options[:resend] || options[:formal]
      received_at = options[:received_at] || Time.now

      observed = observe_payload(payload, options)
      @sequence += 1

      entry = Entry.new(
        id: options[:id] || "observation-#{@sequence}",
        region: region,
        batch: batch,
        coverage: coverage,
        address: observed[:address] || options[:address] || options[:url],
        source: options[:source],
        response_kind: observed[:response_kind],
        http_status: observed[:http_status],
        headers: observed[:headers],
        body: observed[:body],
        raw_fields: observed[:raw_fields],
        item_fields: observed[:item_fields],
        items: observed[:items],
        raw_items: observed[:raw_items],
        received_at: received_at,
        sequence: @sequence,
        parsed: observed[:parsed],
        parsed_error: observed[:parsed_error],
        format: options[:format] || options[:response_kind] || options[:kind],
        formal_resend: formal_resend
      )

      store(entry)
      entry
    end

    alias ingest record
    alias receive record
    alias add record

    def process(payload = nil, **options)
      record(payload, **options)
      receipt(region: required_option(options, :region).to_s,
              batch: required_option(options, :batch).to_s)
    end

    def facts(region:, batch:)
      region = region.to_s
      batch = batch.to_s
      @facts.each_with_object({}) do |((fact_region, fact_batch, item), fact), result|
        next unless fact_region == region && fact_batch == batch
        next if @pending_facts.key?([fact_region, fact_batch, item])

        result[item] = fact.value
      end
    end

    alias confirmed_facts facts
    alias confirmed facts

    def published_facts(region:, batch:)
      region = region.to_s
      batch = batch.to_s
      @facts.each_with_object({}) do |((fact_region, fact_batch, item), fact), result|
        next unless fact_region == region && fact_batch == batch

        result[item] = fact.value
      end
    end

    def pending_facts(region:, batch:)
      region = region.to_s
      batch = batch.to_s
      @pending_facts.each_with_object({}) do |((fact_region, fact_batch, item), pending), result|
        next unless fact_region == region && fact_batch == batch

        result[item] = pending
      end
    end

    alias pending pending_facts
    alias conflicts pending_facts
    alias unresolved_facts pending_facts

    def fact(region:, batch:, item:)
      @facts[[region.to_s, batch.to_s, normalize_item(item)]]
    end

    def pending_fact(region:, batch:, item:)
      @pending_facts[[region.to_s, batch.to_s, normalize_item(item)]]
    end

    def entries(region: nil, batch: nil, address: nil, response_kind: nil, id: nil)
      region = region.nil? ? nil : region.to_s
      batch = batch.nil? ? nil : batch.to_s
      @entries.select do |entry|
        (region.nil? || entry.region == region) &&
          (batch.nil? || entry.batch == batch) &&
          (address.nil? || entry.address == address) &&
          (response_kind.nil? || entry.response_kind == normalize_kind(response_kind)) &&
          (id.nil? || entry.id == id)
      end
    end

    alias history entries
    alias observations_for entries

    def recall(region: nil, batch: nil, address: nil, response_kind: nil, id: nil)
      entries(region: region, batch: batch, address: address,
              response_kind: response_kind, id: id)
    end

    alias query recall

    def entry(id)
      @entries.find { |entry| entry.id == id }
    end

    def state(region:, batch:)
      @states[[region.to_s, batch.to_s]] || :empty
    end

    def published?(region:, batch:)
      region = region.to_s
      batch = batch.to_s
      @facts.any? do |(fact_region, fact_batch, _item), _fact|
        fact_region == region && fact_batch == batch
      end
    end

    def maintenance?(region:, batch:)
      key = [region.to_s, batch.to_s]
      state(region: region, batch: batch) == :maintenance ||
        state(region: region, batch: batch) == :pending_take ||
        @pending_takes.key?(key)
    end

    def pending?(region:, batch:)
      region = region.to_s
      batch = batch.to_s
      @pending_facts.any? do |(fact_region, fact_batch, _item), _pending|
        fact_region == region && fact_batch == batch
      end
    end

    def pending_takes(region: nil, batch: nil)
      region = region.nil? ? nil : region.to_s
      batch = batch.nil? ? nil : batch.to_s
      @pending_takes.each_with_object([]) do |((take_region, take_batch), takes), result|
        next unless region.nil? || take_region == region
        next unless batch.nil? || take_batch == batch

        result.concat(takes)
      end
    end

    def batches(region: nil)
      region = region.nil? ? nil : region.to_s
      keys = @entries.map { |entry| [entry.region, entry.batch] }
      keys.select { |key_region, _batch| region.nil? || key_region == region }
          .map(&:last)
          .uniq
    end

    def reopen(region:, batch:)
      key = [region.to_s, batch.to_s]
      @reopened[key] = true
      @states[key] = :open
      batch
    end

    alias reopen_batch reopen
    alias reopen! reopen

    def reopened?(region:, batch:)
      !!@reopened[[region.to_s, batch.to_s]]
    end

    def receipt(region:, batch:)
      Receipt.new(ledger: self, region: region.to_s, batch: batch.to_s)
    end

    def response_kinds(region:, batch:)
      receipt(region: region, batch: batch).response_kinds
    end

    def resolve(region:, batch:, item:, value: nil)
      region = region.to_s
      batch = batch.to_s
      item = normalize_item(item)
      key = [region, batch, item]
      pending = @pending_facts[key]
      return false unless pending

      candidates = pending.candidates
      chosen = if value.nil?
                 candidates.last
               else
                 target = quantity_from(value)
                 candidates.find { |candidate| same_value?(candidate.value, target) }
               end
      return false unless chosen

      fact = Fact.new(region: region, batch: batch, item: item, candidate: chosen, confirmed_at: Time.now)
      @facts[key] = fact
      @pending_facts.delete(key)
      true
    end

    alias resolve_conflict resolve

    private

    def store(entry)
      @entries << entry

      if entry.maintenance?
        take_key = [entry.region, entry.batch]
        @pending_takes[take_key] << entry
        @states[take_key] = :pending_take unless published?(region: entry.region, batch: entry.batch)
      elsif entry.items.any?
        merge(entry)
      end

      entry
    end

    def merge(entry)
      key = [entry.region, entry.batch]
      had_pending_take = @pending_takes.key?(key)
      @states[key] = :open

      if had_pending_take
        entry.reopened = true
        @reopened[key] = true
        @pending_takes.delete(key)
      end

      entry.items.each do |item, value|
        fact_key = [entry.region, entry.batch, item]
        candidate = candidate_for(entry, item, value)

        if (pending = @pending_facts[fact_key])
          pending.add(candidate)
          next
        end

        fact = @facts[fact_key]

        if fact.nil?
          @facts[fact_key] = Fact.new(
            region: entry.region,
            batch: entry.batch,
            item: item,
            candidate: candidate,
            confirmed_at: entry.received_at
          )
        elsif same_value?(fact.value, value)
          fact.corroborate(candidate)
        else
          fact.status = :pending
          pending = PendingFact.new(
            region: entry.region,
            batch: entry.batch,
            item: item,
            candidates: [candidate_for_fact(fact, entry), candidate],
            reason: conflict_reason(entry, fact)
          )
          @pending_facts[fact_key] = pending
        end
      end
    end

    def candidate_for(entry, item, value)
      Candidate.new(
        value: value,
        raw_value: entry.raw_items[item],
        address: entry.address,
        entry_id: entry.id,
        response_kind: entry.response_kind,
        raw_fields: entry.fields_for(item) || entry.raw_fields,
        received_at: entry.received_at
      )
    end

    def candidate_for_fact(fact, entry)
      Candidate.new(
        value: fact.value,
        raw_value: fact.raw_value,
        address: fact.address,
        entry_id: fact.entry_id,
        response_kind: fact.response_kind,
        raw_fields: fact.raw_fields,
        received_at: entry.received_at
      )
    end

    def conflict_reason(entry, fact)
      return :formal_resend unless entry.formal_resend?

      fact_entry = entry(fact.entry_id)
      same_coverage = fact_entry && fact_entry.coverage == entry.coverage
      same_coverage ? :formal_resend_same_coverage : :formal_resend_different_coverage
    end

    def same_value?(left, right)
      if left.is_a?(Numeric) && right.is_a?(Numeric)
        left == right
      else
        left.to_s == right.to_s
      end
    end

    def observe_payload(payload, options)
      # HTTParty::Response overrides #nil? to reflect an empty body, so identity
      # is the only safe test for an absent payload here.
      if payload.equal?(nil)
        return observe_envelope(options) if options.key?(:body) || options.key?(:parsed)

        raise ArgumentError, 'an inventory response (body, parsed value or HTTParty::Response) is required'
      end

      if response_like?(payload)
        observe_response(payload, options)
      elsif envelope?(payload)
        observe_envelope(payload.merge(options))
      else
        observe_value(payload, options)
      end
    end

    def response_like?(payload)
      payload.respond_to?(:parsed_response) &&
        payload.respond_to?(:headers) &&
        payload.respond_to?(:code) &&
        payload.respond_to?(:body)
    end

    def envelope?(payload)
      return false unless payload.is_a?(Hash)

      has_body = key?(payload, :body) || key?(payload, :parsed) || key?(payload, :parsed_response)
      has_meta = key?(payload, :headers) || key?(payload, :status) || key?(payload, :code) ||
        key?(payload, :content_type) || key?(payload, :parsed_error)
      has_body && has_meta
    end

    def observe_response(response, options)
      body = response.body
      headers = options[:headers] || (response.respond_to?(:headers) ? response.headers : nil)
      status = options[:status] || options[:code] || (response.respond_to?(:code) ? response.code : 200)
      parsed, parsed_error = parsed_response_of(response)
      address = options[:address] || options[:url] || request_address(response)

      finalize_observation(
        body: body,
        headers: headers,
        status: status,
        parsed: parsed,
        parsed_error: parsed_error,
        address: address,
        options: options
      )
    end

    def observe_envelope(envelope)
      body = read_key(envelope, :body)
      headers = read_key(envelope, :headers)
      status = read_key(envelope, :status) || read_key(envelope, :code) || 200
      parsed = read_key(envelope, :parsed) || read_key(envelope, :parsed_response)
      parsed_error = read_key(envelope, :parsed_error)
      address = read_key(envelope, :address) || read_key(envelope, :url)

      finalize_observation(
        body: body,
        headers: headers,
        status: status,
        parsed: parsed,
        parsed_error: parsed_error,
        address: address,
        options: envelope
      )
    end

    def observe_value(value, options)
      body = options[:body]
      headers = options[:headers]
      status = options[:status] || options[:code] || 200
      address = options[:address] || options[:url]
      parsed = value

      finalize_observation(
        body: body,
        headers: headers,
        status: status,
        parsed: parsed,
        parsed_error: nil,
        address: address,
        options: options
      )
    end

    def finalize_observation(body:, headers:, status:, parsed:, parsed_error:, address:, options:)
      body = body.to_s unless body.nil?
      headers = normalize_headers(headers)
      kind = resolve_kind(options[:response_kind] || options[:kind] || options[:format],
                          headers, parsed, body)
      explicit_kind = !(options[:response_kind] || options[:kind] || options[:format]).nil?
      parsed = parse_body(body, kind, headers) if parsed.nil? && parsed_error.nil? && !body.nil?
      parsed_error ||= @last_parse_error
      @last_parse_error = nil

      items, raw_items, item_fields, raw_fields = extract_fields(kind, parsed, body, headers)
      if maintenance_like?(kind, body, status, explicit_kind, items)
        kind = :maintenance
        items = {}
        raw_items = {}
        item_fields = {}
      end

      {
        response_kind: kind,
        http_status: status.to_i,
        headers: headers,
        body: body,
        parsed: parsed,
        parsed_error: parsed_error,
        raw_fields: raw_fields,
        item_fields: item_fields,
        items: items,
        raw_items: raw_items,
        address: address
      }
    end

    # An HTML maintenance page can be served with status 200, so the body is
    # part of the check. An explicit format means the caller knows the body is
    # inventory, and it is left to the format parser instead.
    def maintenance_like?(kind, body, status, explicit_kind, items)
      return true if kind == :maintenance
      return false if explicit_kind
      return false if items.any?
      return false unless status.to_i == 200
      return false if kind == :json || kind == :csv
      return false if kind == :xml && body.to_s.include?('<inventory')

      maintenance_body?(body)
    end

    def parsed_response_of(response)
      [response.parsed_response, nil]
    rescue StandardError => error
      [nil, error]
    end

    def request_address(response)
      return nil unless response.respond_to?(:request)

      request = response.request
      return nil unless request.respond_to?(:uri)

      request.uri.to_s
    rescue StandardError
      nil
    end

    def normalize_headers(headers)
      return {} if headers.nil?
      return headers.to_hash if headers.respond_to?(:to_hash) && !headers.is_a?(Array)

      headers
    rescue StandardError
      {}
    end

    def resolve_kind(explicit, headers, parsed, body)
      return normalize_kind(explicit) unless explicit.nil?

      content_type = content_type_of(headers)
      type = content_type.to_s.downcase
      html = html_body?(body) || type.include?('text/html') || type.include?('application/xhtml')

      if html
        return :maintenance if maintenance_body?(body)
        return :html
      end

      return :csv if type.include?('csv')
      return :xml if type.include?('xml')
      return :json if type.include?('json') || type.include?('javascript')
      return :plain if type.include?('text/plain')

      case parsed
      when Hash
        :json
      when Array
        csv_rows?(parsed) ? :csv : :json
      else
        return :json if body_looks_like_json?(body)
        return :csv if body_looks_like_csv?(body)

        :plain
      end
    end

    def normalize_kind(kind)
      return kind if kind.is_a?(Symbol)

      case kind.to_s.downcase
      when 'json', 'application/json' then :json
      when 'csv', 'text/csv', 'application/csv' then :csv
      when 'xml', 'text/xml', 'application/xml' then :xml
      when 'html', 'text/html' then :html
      when 'maintenance', 'maintenance_page' then :maintenance
      when 'plain', 'text', 'text/plain' then :plain
      else kind.to_s.downcase.to_sym
      end
    end

    def content_type_of(headers)
      value = header_value(headers, 'content-type')
      value = value.first if value.is_a?(Array)
      value
    end

    def header_value(headers, name)
      return nil if headers.nil?
      return nil unless headers.respond_to?(:each)

      headers.each do |key, value|
        return value if key.to_s.casecmp?(name)
      end

      return headers[name] if headers.respond_to?(:[])

      nil
    rescue StandardError
      nil
    end

    def html_body?(body)
      text = body.to_s.lstrip
      text.start_with?('<') && (text.include?('<html') || text.include?('<!doctype') || text.include?('<body'))
    end

    def maintenance_body?(body)
      MAINTENANCE_TEXT.match?(body.to_s)
    end

    def body_looks_like_json?(body)
      text = body.to_s.lstrip
      text.start_with?('{') || text.start_with?('[')
    end

    def body_looks_like_csv?(body)
      text = body.to_s
      !text.empty? && text.include?(',') && text.include?("\n")
    end

    def csv_rows?(parsed)
      parsed.is_a?(Array) && parsed.all? { |row| row.is_a?(Array) }
    end

    def parse_body(body, kind, headers)
      case kind
      when :json
        JSON.parse(strip_utf8_bom(body))
      when :csv
        CSV.parse(strip_utf8_bom(body))
      when :xml
        HTTParty::Parser.call(body, :xml)
      else
        nil
      end
    rescue StandardError => error
      @last_parse_error = error
      nil
    end

    def strip_utf8_bom(string)
      string = string.to_s
      return string unless string.bytesize >= 3
      return string unless string.encoding == Encoding::UTF_8 || string.encoding == Encoding::BINARY
      return string.byteslice(3..-1) if string.getbyte(0) == 0xEF && string.getbyte(1) == 0xBB && string.getbyte(2) == 0xBF

      string
    end

    def extract_fields(kind, parsed, body, _headers)
      case kind
      when :json, :xml then extract_structured(parsed)
      when :csv then extract_csv(parsed || body)
      else [{}, {}, {}, parsed || body]
      end
    end

    def extract_structured(parsed)
      case parsed
      when Hash
        extract_hash(parsed)
      when Array
        extract_array(parsed)
      else
        [{}, {}, {}, parsed]
      end
    end

    def extract_hash(hash)
      unwrapped = unwrap_hash(hash)
      return extract_array(unwrapped) if unwrapped.is_a?(Array)
      return extract_row_records([unwrapped], unwrapped) if row_hash?(unwrapped)

      items = {}
      raw_items = {}
      item_fields = {}

      unwrapped.each do |item, value|
        quantity = quantity_from(value)
        next if quantity.nil?

        normalized_item = normalize_item(item)
        next if normalized_item.nil?

        items[normalized_item] = quantity
        raw_items[normalized_item] = raw_quantity_from(value)
        item_fields[normalized_item] = { item => raw_quantity_from(value) }
      end

      [items, raw_items, item_fields, unwrapped]
    end

    def extract_array(array)
      unwrapped = unwrap_array(array)
      if unwrapped.all? { |row| row.is_a?(Array) }
        return extract_csv(unwrapped)
      end

      extract_row_records(unwrapped, array)
    end

    def extract_row_records(records, raw)
      items = {}
      raw_items = {}
      item_fields = {}

      records.each do |record|
        next unless record.is_a?(Hash)

        item = item_from(record)
        quantity = quantity_from(field_from(record, QUANTITY_FIELDS_TOKENS))
        next if item.nil? || quantity.nil?

        normalized_item = normalize_item(item)
        next if normalized_item.nil?

        items[normalized_item] = quantity
        raw_items[normalized_item] = raw_quantity_from(field_from(record, QUANTITY_FIELDS_TOKENS))
        item_fields[normalized_item] = stringify_keys(record)
      end

      [items, raw_items, item_fields, raw]
    end

    def extract_csv(parsed)
      rows = parsed.is_a?(String) ? CSV.parse(strip_utf8_bom(parsed)) : parsed
      rows = rows.map { |row| Array(row).map { |cell| cell.nil? ? nil : cell.to_s } }
      rows.reject! { |row| row.all? { |cell| cell.nil? || cell.strip.empty? } }
      return [{}, {}, {}, rows] if rows.empty?

      header = rows.first
      if header_mode?(header)
        extract_csv_records(rows)
      elsif matrix_mode?(rows)
        extract_csv_matrix(rows)
      else
        extract_csv_pairs(rows)
      end
    end

    def header_mode?(header)
      return false unless item_index(header) && quantity_index(header)

      true
    end

    def item_index(header)
      index = header.index do |cell|
        tokens = tokenize(cell)
        ITEM_FIELDS_TOKENS.any? { |field| tokens.include?(tokenize(field)) }
      end
      index.nil? ? nil : index
    end

    def quantity_index(header)
      index = header.index do |cell|
        tokens = tokenize(cell)
        QUANTITY_FIELDS_TOKENS.any? { |field| tokens.include?(tokenize(field)) }
      end
      index.nil? ? nil : index
    end

    def extract_csv_records(rows)
      header = rows.first
      item_index = item_index(header)
      quantity_index = quantity_index(header)
      items = {}
      raw_items = {}
      item_fields = {}

      rows[1..-1].each do |row|
        item = row[item_index]
        raw = row[quantity_index]
        quantity = quantity_from(raw)
        next if item.nil? || quantity.nil?

        normalized_item = normalize_item(item)
        next if normalized_item.nil?

        items[normalized_item] = quantity
        raw_items[normalized_item] = raw
        item_fields[normalized_item] = header.each_with_index.each_with_object({}) do |(name, index), fields|
          fields[name] = row[index]
        end
      end

      [items, raw_items, item_fields, rows]
    end

    def matrix_mode?(rows)
      return false if rows.size < 2

      header = rows.first
      values = rows[1]
      header.any? && header.none? { |cell| numeric? cell } &&
        values.any? { |cell| numeric? cell }
    end

    def extract_csv_matrix(rows)
      header = rows.first
      values = rows[1]
      items = {}
      raw_items = {}
      item_fields = {}

      header.each_with_index do |item, index|
        raw = values[index]
        quantity = quantity_from(raw)
        next if item.nil? || quantity.nil?

        normalized_item = normalize_item(item)
        next if normalized_item.nil?

        items[normalized_item] = quantity
        raw_items[normalized_item] = raw
        item_fields[normalized_item] = { item => raw }
      end

      [items, raw_items, item_fields, rows]
    end

    def extract_csv_pairs(rows)
      items = {}
      raw_items = {}
      item_fields = {}

      rows.each do |row|
        item = row[0]
        raw = row[1]
        quantity = quantity_from(raw)
        next if item.nil? || quantity.nil?

        normalized_item = normalize_item(item)
        next if normalized_item.nil?

        items[normalized_item] = quantity
        raw_items[normalized_item] = raw
        item_fields[normalized_item] = { 'item' => item, 'quantity' => raw }
      end

      [items, raw_items, item_fields, rows]
    end

    def unwrap_hash(hash)
      return hash unless hash.is_a?(Hash)

      WRAPPER_KEYS.each do |key|
        value = read_key(hash, key)
        next unless value.is_a?(Hash) || value.is_a?(Array)

        return value
      end

      hash
    end

    def unwrap_array(array)
      return array unless array.is_a?(Array)

      if array.size == 1 && array.first.is_a?(Array)
        array.first
      else
        array
      end
    end

    def row_hash?(hash)
      !item_from(hash).nil? && !quantity_from(field_from(hash, QUANTITY_FIELDS_TOKENS)).nil?
    end

    def item_from(record)
      value = field_from(record, ITEM_FIELDS_TOKENS)
      return nil if value.nil? || value.to_s.strip.empty?

      value
    end

    def field_from(record, tokens)
      return nil unless record.respond_to?(:each_pair)

      record.each_pair do |key, value|
        next unless tokens.any? { |token| tokenize(token) == tokenize(key) }

        return value
      end

      nil
    end

    def tokenize(value)
      value.to_s.downcase.gsub(/[_\s\-]/, '')
    end

    def normalize_item(item)
      return nil if item.nil?

      text = item.to_s.strip
      return nil if text.empty?

      text
    end

    def quantity_from(value)
      if value.is_a?(Hash)
        return quantity_from(field_from(value, QUANTITY_FIELDS_TOKENS))
      end
      return value if value.is_a?(Integer)

      if value.is_a?(Float)
        return value.to_i if value.finite? && (value % 1).zero?

        return value
      end

      return nil if value.nil?

      text = value.to_s.strip
      return nil if text.empty?
      return text.to_i if text.match?(/\A[+-]?\d+\z/)
      return text.to_f if text.match?(/\A[+-]?\d+\.\d+\z/)

      text
    end

    def raw_quantity_from(value)
      value.is_a?(Hash) ? field_from(value, QUANTITY_FIELDS_TOKENS) : value
    end

    def numeric?(value)
      text = value.to_s.strip
      !text.empty? && text.match?(/\A[+-]?\d+(\.\d+)?\z/)
    end

    def stringify_keys(hash)
      hash.each_with_object({}) { |(key, value), result| result[key.to_s] = value }
    end

    def key?(hash, name)
      hash.key?(name) || hash.key?(name.to_s)
    end

    def read_key(hash, name)
      return hash[name] if hash.key?(name)

      hash[name.to_s]
    end

    def required_option(options, name)
      value = options[name]
      raise ArgumentError, "#{name} is required" if value.nil?

      value
    end

    def normalize_key_option(value)
      value.nil? ? nil : value.to_s
    end
  end
end

module HTTParty
  Inventory = InventoryLedger
  InventoryReconciler = InventoryLedger
  InventoryReconciliation = InventoryLedger
  InventoryRegistry = InventoryLedger
  StockLedger = InventoryLedger
  BatchLedger = InventoryLedger
end
