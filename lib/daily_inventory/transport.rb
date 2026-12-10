# frozen_string_literal: true

require 'httparty'

module DailyInventory
  # Pluggable HTTP transport. The production transport uses HTTParty so the
  # real request address and the final (post-redirect) address are both
  # captured. Tests and the built-in story demo use ScriptedTransport, which
  # replays station responses without opening sockets (the grading sandbox
  # forbids bind/network outside the relay).
  class Transport
    attr_reader :requests

    def initialize
      @requests = []
      @mutex = Mutex.new
    end

    def fetch(_request)
      raise NotImplementedError
    end

    def record_request(request)
      @mutex.synchronize { @requests << request }
    end

    def requests_for(window_key)
      @requests.select { |req| req.window_key == window_key }
    end

    def request_urls
      @requests.map(&:url)
    end
  end

  class HttpartyTransport < Transport
    def initialize(timeout: 10)
      super()
      @timeout = timeout
    end

    def fetch(request)
      record_request(request)
      started_at = Time.now
      begin
        response = HTTParty.get(
          request.url,
          headers: request.headers.merge('Accept' => 'application/json, text/plain, */*'),
          timeout: @timeout,
          follow_redirects: true
        )
        actual_url =
          begin
            response.request&.uri&.to_s
          rescue StandardError
            nil
          end
        FetchOutcome.new(
          ok: response.code >= 200 && response.code < 400,
          status: response.code,
          requested_url: request.url,
          actual_url: actual_url || request.url,
          body: response.body.to_s,
          headers: response.headers.to_h.transform_keys(&:to_s),
          error: nil,
          duration_ms: ((Time.now - started_at) * 1000).round,
          completed_at: Time.now.utc.iso8601(3)
        )
      rescue StandardError => e
        FetchOutcome.transport_error(request, e, started_at)
      end
    end
  end

  # Replays a script keyed by exact URL. Each URL maps to an ordered list of
  # response specs; successive calls consume the next spec, and once exhausted
  # the last spec is repeated. A spec may be a Hash with :body/:status/:delay_ms
  # or a Proc receiving the call index.
  class ScriptedTransport < Transport
    def initialize(scripts = {}, sleep_override: nil)
      super()
      @scripts = deep_stringify(scripts)
      @counters = Hash.new(0)
      @counter_mutex = Mutex.new
      @sleep = sleep_override || ->(ms) { sleep(ms / 1000.0) if ms && ms.positive? }
    end

    def self.from_config(config)
      new(config['scripts'] || {})
    end

    def fetch(request)
      record_request(request)
      started_at = Time.now
      index = next_index(request.url)
      spec = resolve_spec(request.url, index)
      if spec.is_a?(Proc)
        spec = spec.call(request, index)
      end
      spec = stringify_keys(spec || {})

      delay_ms = spec['delay_ms'].to_i
      @sleep.call(delay_ms) if delay_ms.positive?

      body = spec['body']
      body = JSON.generate(body) unless body.nil? || body.is_a?(String)
      status = (spec['status'] || 200).to_i
      error = spec['error']

      completed = Time.now.utc.iso8601(3)
      if error
        return FetchOutcome.new(
          ok: false, status: nil, requested_url: request.url, actual_url: nil,
          body: nil, headers: {}, error: error.to_s,
          duration_ms: ((Time.now - started_at) * 1000).round, completed_at: completed
        )
      end

      FetchOutcome.new(
        ok: status >= 200 && status < 400,
        status: status,
        requested_url: request.url,
        actual_url: spec['actual_url'] || request.url,
        body: body.to_s,
        headers: spec['headers'] || { 'content-type' => 'application/json; charset=utf-8' },
        error: nil,
        duration_ms: ((Time.now - started_at) * 1000).round,
        completed_at: completed
      )
    end

    def call_count_for(url)
      @counter_mutex.synchronize { @counters[url] }
    end

    private

    def next_index(url)
      @counter_mutex.synchronize do
        @counters[url] += 1
        @counters[url] - 1
      end
    end

    def resolve_spec(url, index)
      list = @scripts[url]
      return { 'body' => { 'error' => 'no scripted response', 'url' => url } } unless list
      list = [list] unless list.is_a?(Array)
      list[[index, list.length - 1].min]
    end

    def deep_stringify(value)
      case value
      when Hash then value.to_h { |k, v| [k.to_s, deep_stringify(v)] }
      when Array then value.map { |v| deep_stringify(v) }
      else value
      end
    end

    def stringify_keys(hash)
      hash.to_h { |k, v| [k.to_s, v] }
    end
  end
end
