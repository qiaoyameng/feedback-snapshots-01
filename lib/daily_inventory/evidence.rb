# frozen_string_literal: true

require 'time'
require 'digest'

module DailyInventory
  # A single requested HTTP call. The URL here is the address the tracker was
  # asked to request; the completed outcome carries the final effective URL
  # after any redirects so both addresses remain visible as evidence.
  FetchRequest = Struct.new(:url, :method, :headers, :tag, :window_key, :station, :role, keyword_init: true) do
    def initialize(url:, method: 'GET', headers: {}, tag: nil, window_key: nil, station: nil, role: nil)
      super
      self.method = method.to_s.upcase
      self.headers ||= {}
    end

    def log_line
      "#{method} #{url}"
    end
  end

  FetchOutcome = Struct.new(
    :ok, :status, :requested_url, :actual_url, :body, :headers, :error,
    :duration_ms, :completed_at, keyword_init: true
  ) do
    def self.transport_error(request, error, started_at)
      new(
        ok: false, status: nil, requested_url: request.url, actual_url: nil,
        body: nil, headers: {}, error: "#{error.class}: #{error.message}",
        duration_ms: ((Time.now - started_at) * 1000).round,
        completed_at: Time.now.utc.iso8601(3)
      )
    end
  end

  # The persisted evidence record for one delivery attempt.
  FetchRecord = Struct.new(
    :seq, :tag, :window_key, :station, :role, :method, :requested_url,
    :actual_url, :status, :ok, :error, :requested_at, :completed_at,
    :duration_ms, :transport, :body_sha256, :body_bytes, :body_file,
    :declaration, :request_performed, keyword_init: true
  ) do
    def declared_key
      declaration&.declared_window_key
    end

    def content_fingerprint
      declaration&.content_fingerprint
    end

    def to_h
      hash = {}
      each_pair { |key, value| hash[key] = value }
      hash[:declaration] = declaration.is_a?(BodyParser::ParsedBody) ? declaration.to_h : declaration
      hash
    end

    def evidence_summary
      {
        'seq' => seq,
        'tag' => tag,
        'window_key' => window_key,
        'station' => station,
        'role' => role,
        'method' => method,
        'requested_url' => requested_url,
        'actual_url' => actual_url,
        'status' => status,
        'ok' => ok,
        'error' => error,
        'requested_at' => requested_at,
        'completed_at' => completed_at,
        'duration_ms' => duration_ms,
        'transport' => transport,
        'body_sha256' => body_sha256,
        'body_bytes' => body_bytes,
        'body_file' => body_file,
        'request_performed' => request_performed,
        'declared' => declaration && {
          'region' => declaration.region,
          'region_label' => declaration.region_label,
          'date' => declaration.date,
          'date_label' => declaration.date_label,
          'window_key' => declaration.declared_window_key,
          'report_id' => declaration.report_id,
          'revision' => declaration.revision,
          'fingerprint' => declaration.content_fingerprint,
          'content_rows' => declaration.content_rows,
          'format' => declaration.format
        }
      }
    end
  end

  # Builds a FetchRecord from a transport outcome and parses the body.
  class EvidenceFactory
    def initialize(clock: -> { Time.now.utc })
      @clock = clock
      @seq = 0
      @completion_seq = 0
      @completion_mutex = Mutex.new
    end

    def next_seq
      @seq += 1
    end

    def next_completion_seq
      @completion_mutex.synchronize { @completion_seq += 1 }
    end

    def build(request, outcome, transport_name, body_file: nil, request_performed: true)
      seq = next_seq
      body = outcome.body.to_s
      declaration = BodyParser.parse(body) unless body.empty?
      requested_at = @clock.call.iso8601(3)

      FetchRecord.new(
        seq: seq,
        tag: request.tag || "fetch-#{seq}",
        window_key: request.window_key,
        station: request.station,
        role: request.role,
        method: request.method,
        requested_url: outcome.requested_url || request.url,
        actual_url: outcome.actual_url,
        status: outcome.status,
        ok: outcome.ok,
        error: outcome.error,
        requested_at: requested_at,
        completed_at: outcome.completed_at || @clock.call.iso8601(3),
        duration_ms: outcome.duration_ms,
        transport: transport_name,
        body_sha256: Digest::SHA256.hexdigest(body),
        body_bytes: body.bytesize,
        body_file: body_file,
        declaration: declaration,
        request_performed: request_performed
      )
    end

    # The pre-existing Monday delivery: evidence is carried in the state but
    # no HTTP request is ever issued for it.
    def build_predelivered(spec, body)
      seq = 0
      declaration = BodyParser.parse(body) unless body.to_s.empty?
      FetchRecord.new(
        seq: seq,
        tag: spec['tag'] || 'predelivered',
        window_key: spec['window_key'],
        station: spec['station'] || 'old',
        role: spec['role'] || 'predelivered',
        method: spec['method'] || 'GET',
        requested_url: spec['requested_url'],
        actual_url: spec['actual_url'] || spec['requested_url'],
        status: spec['status'] || 200,
        ok: true,
        error: nil,
        requested_at: spec['requested_at'] || @clock.call.iso8601(3),
        completed_at: spec['completed_at'] || spec['requested_at'] || @clock.call.iso8601(3),
        duration_ms: 0,
        transport: 'ledger-state',
        body_sha256: Digest::SHA256.hexdigest(body.to_s),
        body_bytes: body.to_s.bytesize,
        body_file: spec['body_file'],
        declaration: declaration,
        request_performed: false
      )
    end
  end
end
