$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'digest'
require 'httparty'
require 'json'
require 'pp'
require 'set'
require 'time'

# Inventory reconciliation across the legacy CSV increment and the newer JSON
# snapshot. The response media type decides the parser; parameters such as
# profile are not part of that media type. Receipts keep the bytes that arrived
# (through the parsed body), where they came from, and the event they confirm.
module Warehouse
  INCREMENT_HEADER = %w[region seq slot state].freeze
  CSV_MEDIA_TYPES = %w[text/csv application/csv text/comma-separated-values].freeze
  JSON_MEDIA_TYPES = %w[
    application/json application/vnd.api+json application/hal+json text/json
  ].freeze

  def self.field(hash, key)
    return hash[key] if hash.key?(key)
    return hash[key.to_sym] if hash.key?(key.to_sym)
    nil
  end

  # What HTTParty read back from one response: the media type it used for
  # format detection, the parser format, and the parsed body.
  class Readback
    attr_reader :response, :body, :content_type, :media_type, :parser_format, :payload, :error

    def initialize(response)
      @response = response
      @body = response.body.to_s
      @content_type = response.headers['content-type'].to_s
      @media_type = @content_type.split(';', 2).first.to_s.strip.downcase
      @parser_format = HTTParty::Parser.format_from_mimetype(@content_type) unless @content_type.empty?
      begin
        @payload = response.parsed_response
      rescue StandardError => e
        @payload = nil
        @error = "#{e.class}: #{e.message}"
      end
    end

    def success?
      response.code >= 200 && response.code < 300
    end

    def source
      return @source if defined?(@source)

      @source =
        if CSV_MEDIA_TYPES.include?(media_type) && legacy_shape?
          :legacy_csv
        elsif JSON_MEDIA_TYPES.include?(media_type) && !normalized_json.nil?
          :inventory_json
        end
    end

    def legacy_shape?
      return false unless payload.is_a?(Array)
      return false unless payload.first == INCREMENT_HEADER

      payload[1..-1].all? do |row|
        row.is_a?(Array) && row.length == 4 &&
          !row[0].to_s.strip.empty? &&
          row[1].to_s.match?(/\A\d+\z/) &&
          !row[2].to_s.strip.empty? &&
          !row[3].to_s.strip.empty?
      end
    end

    def normalized_json
      return @normalized_json if defined?(@normalized_json)

      @normalized_json = build_normalized_json
    end

    private

    def build_normalized_json
      return nil unless payload.is_a?(Hash)

      region = Warehouse.field(payload, 'region')
      version = Warehouse.field(payload, 'version')
      covered_through = Warehouse.field(payload, 'covered_through')
      coverage = Warehouse.field(payload, 'coverage')
      items = Warehouse.field(payload, 'items')

      return nil if region.nil? || version.nil? || covered_through.nil? || coverage.nil? || items.nil?
      return nil if region.to_s.strip.empty?
      return nil unless %w[partial complete].include?(coverage.to_s)
      return nil unless items.is_a?(Array)

      normalized_items = items.map do |item|
        return nil unless item.is_a?(Hash)

        slot = Warehouse.field(item, 'slot')
        state = Warehouse.field(item, 'state')
        return nil if slot.nil? || state.nil?

        {'slot' => slot.to_s, 'state' => state.to_s}
      end

      {
        'region' => region.to_s,
        'version' => Integer(version),
        'covered_through' => Integer(covered_through),
        'coverage' => coverage.to_s,
        'items' => normalized_items
      }
    rescue ArgumentError, TypeError
      nil
    end
  end

  Receipt = Struct.new(
    :id,
    :arrived_at,
    :region,
    :source,
    :content_type,
    :media_type,
    :parser_format,
    :position,
    :coverage,
    :payload,
    :body,
    :fingerprint,
    :status,
    :note,
    keyword_init: true
  ) do
    def seq
      position && position[:kind] == :seq ? position[:value] : nil
    end

    def version
      position && position[:kind] == :version ? position[:value] : nil
    end

    def reopen
      {
        id: id,
        arrived_at: arrived_at.utc.iso8601,
        region: region,
        source: source,
        media_type: media_type,
        parser_format: parser_format,
        position: position,
        coverage: coverage,
        payload: payload,
        body: body,
        status: status,
        note: note
      }
    end
  end

  RegionState = Struct.new(
    :slots,
    :confirmed_through,
    :observed_through,
    :complete_version,
    keyword_init: true
  ) do
    def snapshot
      {
        slots: slots.dup,
        confirmed_through: confirmed_through,
        observed_through: observed_through,
        complete_version: complete_version
      }
    end
  end

  class State
    attr_reader :regions

    def initialize(seed = {})
      @regions = seed.each_with_object({}) do |(region, slots), hash|
        hash[region.to_s] = RegionState.new(
          slots: slots.each_with_object({}) { |(slot, value), inner| inner[slot.to_s] = value },
          confirmed_through: nil,
          observed_through: nil,
          complete_version: nil
        )
      end
      @postings = []
    end

    def region(name)
      @regions[name] ||= RegionState.new(
        slots: {},
        confirmed_through: nil,
        observed_through: nil,
        complete_version: nil
      )
    end

    def record(action, details)
      @postings << {action: action}.merge(details)
    end

    def snapshot
      {
        regions: @regions.keys.sort.each_with_object({}) do |name, hash|
          hash[name] = @regions[name].snapshot
        end,
        postings: @postings.size
      }
    end
  end

  class Ledger
    attr_reader :receipts

    def initialize(seed: {})
      @seed = seed
      @receipts = []
      @state = fresh_state
      @confirmed_fingerprints = Set.new
      @applied_seq_events = Set.new
      @next_id = 0
    end

    def ingest(response, arrived_at:)
      readback = Readback.new(response)
      created = build_receipts(readback, arrived_at)

      created.each do |receipt|
        receipt.id = @next_id
        @next_id += 1
        receipt.status, receipt.note = disposition(receipt)

        if receipt.status == :confirmed
          apply(@state, receipt)
          remember(receipt)
        end

        @receipts << receipt
      end

      created
    end

    # Replays only confirmed receipts that arrived by the given time. Pending,
    # duplicate and stale receipts never changed the ledger, so they are not
    # replayed either.
    def reopen(at:)
      state = fresh_state
      receipts.each do |receipt|
        next unless receipt.status == :confirmed
        next unless receipt.arrived_at <= at

        apply(state, receipt)
      end
      state
    end

    private

    def fresh_state
      State.new(@seed)
    end

    def build_receipts(readback, arrived_at)
      if readback.source == :legacy_csv
        legacy_receipts(readback, arrived_at)
      elsif readback.source == :inventory_json
        [json_receipt(readback, arrived_at)]
      else
        [unconfirmed_receipt(readback, arrived_at)]
      end
    end

    def content_columns(readback, arrived_at)
      {
        arrived_at: arrived_at,
        body: readback.body,
        content_type: readback.content_type,
        media_type: readback.media_type,
        parser_format: readback.parser_format
      }
    end

    def legacy_receipts(readback, arrived_at)
      body = readback.body.dup
      rows = readback.payload[1..-1]
      rows.group_by { |row| [row[0].to_s, row[1].to_i] }.map do |(region, seq), grouped|
        payload = {
          'rows' => grouped.map { |row| {'slot' => row[2].to_s, 'state' => row[3].to_s} }
        }

        Receipt.new(
          content_columns(readback, arrived_at).merge(
            region: region,
            source: :legacy_csv,
            position: {kind: :seq, value: seq},
            coverage: nil,
            payload: payload,
            body: append_body(body, rows),
            fingerprint: fingerprint(:legacy_csv, region, {kind: :seq, value: seq}, payload)
          )
        )
      end
    end

    def json_receipt(readback, arrived_at)
      payload = readback.normalized_json
      position = {kind: :version, value: payload['version']}

      Receipt.new(
        content_columns(readback, arrived_at).merge(
          region: payload['region'],
          source: :inventory_json,
          position: position,
          coverage: payload['coverage'],
          payload: payload,
          body: readback.body.dup,
          fingerprint: fingerprint(:inventory_json, payload['region'], position, payload)
        )
      )
    end

    def unconfirmed_receipt(readback, arrived_at)
      note = readback.error ||
        'the media type and a valid inventory body could not both be confirmed'

      Receipt.new(
        content_columns(readback, arrived_at).merge(
          region: nil,
          source: readback.source,
          position: nil,
          coverage: nil,
          payload: readback.payload,
          body: readback.body.dup,
          fingerprint: nil,
          status: :pending,
          note: note
        )
      )
    end

    # A CSV receipt keeps the rows for its own seq; joining them back with the
    # header gives the exact increment that arrived.
    def append_body(body, rows)
      header = "#{INCREMENT_HEADER.join(',')}\n"
      grouped = rows.map { |row| row.join(',') }.join("\n")
      body.end_with?("\n") ? header + grouped + "\n" : header + grouped
    end

    def fingerprint(source, region, position, payload)
      Digest::SHA256.hexdigest(JSON.generate([source, region, position, payload]))
    end

    def disposition(receipt)
      return [:pending, receipt.note] if receipt.status == :pending
      return [:duplicate, 'the same payload was already confirmed'] if @confirmed_fingerprints.include?(receipt.fingerprint)

      if receipt.source == :legacy_csv
        return [:duplicate, "seq #{receipt.seq} was already confirmed"] if @applied_seq_events.include?([receipt.region, receipt.seq])

        [:confirmed, nil]
      else
        snapshot_disposition(receipt)
      end
    end

    def snapshot_disposition(receipt)
      confirmed_version = @state.region(receipt.region).complete_version

      if confirmed_version && receipt.version < confirmed_version
        return [:pending, "version #{receipt.version} is older than confirmed version #{confirmed_version}"]
      end

      if confirmed_version == receipt.version
        return [:pending, "version #{receipt.version} already has a different complete signature"]
      end

      [:confirmed, nil]
    end

    def remember(receipt)
      @confirmed_fingerprints << receipt.fingerprint
      @applied_seq_events << [receipt.region, receipt.seq] if receipt.source == :legacy_csv
    end

    def apply(state, receipt)
      if receipt.source == :legacy_csv
        apply_increment(state, receipt)
      else
        apply_snapshot(state, receipt)
      end
    end

    def apply_increment(state, receipt)
      region = state.region(receipt.region)

      receipt.payload['rows'].each do |row|
        slot = row['slot']
        incoming = row['state']
        old = region.slots[slot]

        if incoming == 'cancelled'
          region.slots.delete(slot)
          state.record(:cancel, region: receipt.region, seq: receipt.seq, slot: slot, from: old)
        else
          region.slots[slot] = incoming
          state.record(:upsert, region: receipt.region, seq: receipt.seq, slot: slot, from: old, to: incoming) unless old == incoming
        end
      end
    end

    def apply_snapshot(state, receipt)
      region = state.region(receipt.region)
      items = receipt.payload['items']
      covered_through = receipt.payload['covered_through']

      if receipt.coverage == 'complete'
        (region.slots.keys - items.map { |item| item['slot'] }).each do |slot|
          old = region.slots.delete(slot)
          state.record(:absent_removal, region: receipt.region, version: receipt.version, slot: slot, from: old)
        end

        region.complete_version = receipt.version
        region.confirmed_through = [region.confirmed_through.to_i, covered_through].max
      end

      items.each do |item|
        slot = item['slot']
        incoming = item['state']
        old = region.slots[slot]
        region.slots[slot] = incoming
        state.record(:upsert, region: receipt.region, version: receipt.version, slot: slot, from: old, to: incoming) unless old == incoming
      end

      region.observed_through = [region.observed_through.to_i, covered_through].max
    end
  end

  # Receipts are looked up by region plus arrival time, or by the event they
  # confirm: the CSV seq or the JSON version.
  class ReceiptBook
    def initialize(receipts)
      @receipts = receipts
    end

    def find(region: nil, at: nil, seq: nil, version: nil, from: nil, to: nil)
      @receipts.select do |receipt|
        next false if region && receipt.region != region
        next false if at && receipt.arrived_at != at
        next false if from && receipt.arrived_at < from
        next false if to && receipt.arrived_at > to
        next false if seq && receipt.seq != seq
        next false if version && receipt.version != version

        true
      end
    end
  end

  # Builds Net::HTTP responses and hands them to HTTParty's real response
  # pipeline, so media type, charset and parsing behave as on the wire.
  class CannedServer
    attr_reader :base_url

    def initialize
      @base_url = 'http://example.com/inventory'
    end

    def deliver(body, content_type, status: 200)
      response = response_class(status).new('1.1', status.to_s, status == 200 ? 'OK' : 'Unconfirmed')
      response.initialize_http_header(
        'Content-Type' => content_type,
        'Content-Length' => body.bytesize.to_s
      )
      response.instance_variable_set(:@body, body)
      response.instance_variable_set(:@read, true)

      request = HTTParty::Request.new(Net::HTTP::Get, base_url)
      request.last_response = response
      request.send(:handle_response, body)
    end

    def close; end

    private

    def response_class(status)
      Net::HTTPResponse::CODE_TO_OBJ[status.to_s] || Net::HTTPOK
    end
  end
end

if $PROGRAM_NAME == __FILE__
  include Warehouse

  def checkpoint(label, ledger, at)
    state = ledger.reopen(at: at)
    puts "#{label} @ #{at.utc.iso8601}"
    pp state.snapshot
    state
  end

  def show_readback(response)
    readback = Warehouse::Readback.new(response)
    puts "  http=#{response.code} content_type=#{response.headers['content-type'].inspect}"
    puts "  body=#{readback.body.inspect}"
    puts "  media_type=#{readback.media_type.inspect} parser_format=#{readback.parser_format.inspect} source=#{readback.source.inspect}"
    pp readback.payload
    readback
  end

  server = Warehouse::CannedServer.new
  base_time = Time.utc(2026, 12, 11, 8, 0, 0)
  ledger = Warehouse::Ledger.new(seed: {'A' => {'W' => 'live', 'X' => 'live'}})

  at_partial = base_time
  response = server.deliver(
    '{"region":"A","version":3,"covered_through":12,"coverage":"partial","items":[{"slot":"X","state":"live"}]}',
    'application/json; profile="urn:warehouse:text/csv"'
  )
  puts 'received A partial version 3'
  show_readback(response)
  partial_receipt = ledger.ingest(response, arrived_at: at_partial).first
  pp partial_receipt.reopen

  at_cancel = at_partial + 60
  response = server.deliver(
    "region,seq,slot,state\nA,12,W,cancelled\n",
    'text/csv; profile="urn:warehouse:application/json"'
  )
  puts 'received A cancellation seq 12'
  show_readback(response)
  cancel_receipt = ledger.ingest(response, arrived_at: at_cancel).first
  pp cancel_receipt.reopen

  at_b = at_cancel + 60
  response = server.deliver(
    '{"region":"B","version":3,"covered_through":12,"coverage":"complete","items":[{"slot":"Y","state":"live"}]}',
    'application/json'
  )
  ledger.ingest(response, arrived_at: at_b)
  b_state = checkpoint('first delivery', ledger, at_b)
  raise 'first delivery mismatch' unless b_state.regions['A'].slots == {'X' => 'live'} &&
    b_state.regions['B'].slots == {'Y' => 'live'}

  at_v4 = at_b + 60
  response = server.deliver(
    '{"region":"A","version":4,"covered_through":15,"coverage":"complete","items":[{"slot":"X","state":"live"}]}',
    'application/json'
  )
  ledger.ingest(response, arrived_at: at_v4)
  v4_state = checkpoint('A complete version 4', ledger, at_v4)
  raise 'confirmed coverage mismatch' unless v4_state.regions['A'].confirmed_through == 15
  raise 'A slots mismatch' unless v4_state.regions['A'].slots == {'X' => 'live'}

  at_replay = at_v4 + 60
  response = server.deliver(
    "region,seq,slot,state\nA,12,W,cancelled\n",
    'text/csv'
  )
  replay = ledger.ingest(response, arrived_at: at_replay).first
  puts "replay of seq 12 status=#{replay.status.inspect} note=#{replay.note.inspect}"
  replay_state = checkpoint('after seq 12 replay', ledger, at_replay)
  raise 'double posting' unless replay_state.snapshot == v4_state.snapshot

  at_seq16 = at_replay + 60
  response = server.deliver(
    "region,seq,slot,state\nA,16,W,stored\n",
    'text/csv'
  )
  seq16_receipt = ledger.ingest(response, arrived_at: at_seq16).first
  seq16_state = checkpoint('A seq 16', ledger, at_seq16)
  raise 'seq 16 not accepted' unless seq16_state.regions['A'].slots == {'X' => 'live', 'W' => 'stored'}

  at_pending = at_seq16 + 60
  response = server.deliver('not an inventory document', 'application/octet-stream')
  pending_receipt = ledger.ingest(response, arrived_at: at_pending).first
  puts "unconfirmed response status=#{pending_receipt.status.inspect} note=#{pending_receipt.note.inspect}"
  after_pending = checkpoint('after unconfirmed response', ledger, at_pending)
  raise 'last valid state changed' unless after_pending.snapshot == seq16_state.snapshot

  book = Warehouse::ReceiptBook.new(ledger.receipts)
  puts 'receipt lookup'
  puts "  A seq 12: #{book.find(region: 'A', seq: 12).map { |receipt| [receipt.id, receipt.arrived_at.utc.iso8601, receipt.status] }.inspect}"
  puts "  A version 3: #{book.find(region: 'A', version: 3).map { |receipt| [receipt.id, receipt.status, receipt.coverage] }.inspect}"
  puts "  A version 4: #{book.find(region: 'A', version: 4).map { |receipt| [receipt.id, receipt.status, receipt.coverage] }.inspect}"
  puts "  B version 3: #{book.find(region: 'B', version: 3).map { |receipt| [receipt.id, receipt.status, receipt.coverage] }.inspect}"

  puts 'reopened source, parse format and confirmation position'
  pp book.find(region: 'A', version: 3).first.reopen
  pp book.find(region: 'A', version: 4).first.reopen
  pp book.find(region: 'A', seq: 16).first.reopen

  puts 'pending receipt'
  pp pending_receipt.reopen

  server.close
  puts 'INVENTORY RECONCILIATION PASSED'
end
