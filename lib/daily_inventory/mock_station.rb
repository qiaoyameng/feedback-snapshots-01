# frozen_string_literal: true

require 'socket'
require 'json'
require 'optparse'

module DailyInventory
  # A zero-dependency mock of the old + backup stations from the story.
  #
  #   ruby bin/daily-inventory mock --port 9100 --conflict
  #
  # Routes (both stations share one port; the path prefix identifies the site):
  #   GET /old/reports/jia/monday   -> 甲周一 (also served for inspection)
  #   GET /old/reports/jia/tuesday -> genuine 甲周二 from the old site (late)
  #   GET /old/reports/yi/tuesday  -> 乙周二, still available on the old site
  #   GET /backup/reports/jia      -> call 1: body declares Monday;
  #                                   call 2+: genuine 甲周二
  #   GET /health
  #
  # The Handler class is socket-free so the routing/scripting can be asserted
  # directly by the acceptance suite inside a sandbox that forbids bind(2).
  class MockStation
    Response = Struct.new(:status, :headers, :body, keyword_init: true)

    class Handler
      def initialize(conflict: true, delay_ms: 0, sleep: nil)
        @conflict = conflict
        @delay_ms = delay_ms
        @sleep = sleep || ->(ms) { sleep(ms / 1000.0) if ms.positive? }
        @backup_calls = 0
        @mutex = Mutex.new
        @request_log = []
      end

      attr_reader :request_log

      def reset!
        @mutex.synchronize { @backup_calls = 0 }
        @request_log.clear
      end

      def backup_call_count
        @mutex.synchronize { @backup_calls }
      end

      # Returns a MockStation::Response for a parsed request. `path` may include
      # a query string.
      def call(method, raw_path, _headers = {})
        path = raw_path.split('?', 2).first
        record_request(method, path)

        case [method.to_s.upcase, path]
        when ['GET', '/health']
          json_response(200, { 'ok' => true, 'backup_calls' => backup_call_count })
        when ['GET', '/old/reports/jia/monday']
          json_response(200, Scenario.jia_monday_old_body)
        when ['GET', '/old/reports/jia/tuesday']
          @sleep.call(@delay_ms)
          json_response(200, Scenario.old_jia_tuesday_body(conflict: @conflict))
        when ['GET', '/old/reports/yi/tuesday']
          json_response(200, Scenario.old_yi_tuesday_body)
        when ['GET', '/backup/reports/jia']
          call_index = next_backup_call
          body =
            if call_index.zero?
              Scenario.backup_jia_first_monday_body
            else
              Scenario.backup_jia_tuesday_body(conflict: @conflict)
            end
          json_response(200, body)
        else
          json_response(404, { 'error' => 'not_found', 'method' => method, 'path' => path })
        end
      rescue StandardError => e
        json_response(500, { 'error' => "#{e.class}: #{e.message}" })
      end

      private

      def record_request(method, path)
        @request_log << { at: Time.now.utc.iso8601(3), method: method.to_s.upcase, path: path }
      end

      def next_backup_call
        @mutex.synchronize do
          index = @backup_calls
          @backup_calls += 1
          index
        end
      end

      def json_response(status, payload)
        body = JSON.pretty_generate(payload, ascii_only: false) + "\n"
        Response.new(
          status: status,
          headers: {
            'Content-Type' => 'application/json; charset=utf-8',
            'Content-Length' => body.bytesize.to_s,
            'Connection' => 'close',
            'Cache-Control' => 'no-store'
          },
          body: body
        )
      end
    end

    # Minimal threaded HTTP/1.1 server (no WEBrick dependency).
    class Server
      def initialize(host: '127.0.0.1', port: 9100, handler: Handler.new)
        @host = host
        @port = port
        @handler = handler
        @server = nil
        @threads = []
        @shutdown = false
      end

      attr_reader :handler, :port

      def start
        @server = TCPServer.new(@host, @port)
        @port = @server.addr[1] if @port.zero?
        yield @port if block_given?
        Thread.abort_on_exception = false
        loop do
          client = @server.accept
          thread = Thread.new(client) { |socket| handle_connection(socket) }
          @threads << thread
        rescue IOError, Errno::EBADF
          break if @shutdown
          retry
        end
      ensure
        @server&.close rescue nil
      end

      def stop
        @shutdown = true
        @server&.close rescue nil
        @threads.each { |thread| thread.kill rescue nil }
      end

      private

      def handle_connection(client)
        begin
          request_line = client.gets&.chomp
          return unless request_line
          method, raw_path, _version = request_line.split(' ', 3)

          headers = {}
          while (line = client.gets)
            line = line.chomp
            break if line.empty?
            key, value = line.split(':', 2)
            headers[key.to_s.downcase] = value.to_s.strip
          end

          if headers['content-length'].to_i.positive?
            client.read(headers['content-length'].to_i)
          end

          response = @handler.call(method, raw_path, headers)
          reason = { 200 => 'OK', 404 => 'Not Found', 500 => 'Internal Server Error' }.fetch(response.status, 'OK')
          header_text = response.headers.map { |key, value| "#{key}: #{value}" }.join("\r\n")
          client.write("HTTP/1.1 #{response.status} #{reason}\r\n#{header_text}\r\n\r\n")
          client.write(response.body)
        rescue StandardError => e
          warn "[mock-station] connection error: #{e.class}: #{e.message}"
        ensure
          client.close rescue nil
        end
      end
    end

    def self.run_cli(argv)
      options = { host: '127.0.0.1', port: 9100, conflict: true, delay_ms: 250 }
      parser = OptionParser.new do |opts|
        opts.banner = 'Usage: daily-inventory mock [options]'
        opts.on('--host HOST', String, 'Bind host (default: 127.0.0.1)') { |value| options[:host] = value }
        opts.on('--port PORT', Integer, 'Bind port (default: 9100)') { |value| options[:port] = value }
        opts.on('--[no-]conflict', 'Serve different (conflict) or identical 甲周二 contents') do |value|
          options[:conflict] = value
        end
        opts.on('--delay-ms MS', Integer, 'Delay for the late old-station 甲周二 reply (default: 250)') do |value|
          options[:delay_ms] = value
        end
      end
      parser.parse!(argv)

      handler = Handler.new(conflict: options[:conflict], delay_ms: options[:delay_ms])
      server = Server.new(host: options[:host], port: options[:port], handler: handler)
      %w[INT TERM].each do |signal|
        Signal.trap(signal) { server.stop; exit 0 }
      end
      server.start do |bound_port|
        warn "[mock-station] old+backup story listening on http://#{options[:host]}:#{bound_port} (conflict=#{options[:conflict]}, delay=#{options[:delay_ms]}ms)"
      end
    end
  end
end
