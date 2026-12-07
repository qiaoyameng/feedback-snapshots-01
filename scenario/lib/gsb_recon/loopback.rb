# frozen_string_literal: true

require "socket"
require "timeout"

module GsbRecon
  # In-process FTP transport used when the sandbox forbids bind/connect on
  # TCP ports. The real Net::FTP client (from the repository's lib/net/ftp.rb)
  # is unchanged; only its Socket construction is redirected to AF_UNIX
  # socket pairs. The same FtpServer::Session handler speaks the protocol on
  # the other end, so command/response and data-channel behaviour are real
  # FTP exchanges, just over an in-process byte stream.
  module Loopback
    CONTROL_PORT = Dataset::CONTROL_PORT if defined?(Dataset)
    CONTROL_PORT = 2121 unless defined?(CONTROL_PORT)

    class Hub
      def initialize
        @listeners = {}
        @mutex = Mutex.new
        @port_seq = 31_000
      end

      def register(listener)
        @mutex.synchronize { @listeners[listener.port] = listener }
      end

      def unregister(port)
        @mutex.synchronize { @listeners.delete(port) }
      end

      def next_port
        @mutex.synchronize { @port_seq += 1 }
      end

      def open_data_pair(port)
        listener = @mutex.synchronize { @listeners[port] }
        raise "no loopback passive listener registered for port #{port}" unless listener
        client_io, server_io = Socket.pair(:UNIX, :STREAM)
        listener.deliver(server_io)
        client_io
      end
    end

    class DataListener
      def initialize(hub)
        @hub = hub
        @port = hub.next_port
        @queue = Queue.new
        hub.register(self)
      end

      attr_reader :port

      def deliver(server_io)
        @queue << server_io
      end

      def accept_io(timeout_seconds: 10)
        Timeout.timeout(timeout_seconds) { @queue.pop }
      end

      def close
        @hub.unregister(@port)
      rescue StandardError
        nil
      end
    end

    class DataFactory
      def initialize(hub)
        @hub = hub
      end

      def open_passive
        DataListener.new(@hub)
      end
    end

    # Wraps the client end of the control pair so Net::FTP's address-family
    # checks see an IPv4-style peer (the passive command path then uses PASV,
    # exactly as against a IPv4 TCP server).
    class ControlSocket
      def initialize(io)
        @io = io
        @fake_addr = Addrinfo.tcp("127.0.0.1", CONTROL_PORT)
      end

      def remote_address
        @fake_addr
      end

      def local_address
        @fake_addr
      end

      def respond_to_missing?(method_name, include_private = false)
        @io.respond_to?(method_name, include_private) || super
      end

      def method_missing(method_name, *args, **kwargs, &block)
        @io.__send__(method_name, *args, **kwargs, &block)
      end
    end

    # Redirects Net::FTP#open_socket to the loopback hub. Control connections
    # reuse a pre-created pair; passive data connections are paired on demand.
    module NetFtpPatch
      def self.apply!(control_client_io, hub)
        Net::FTP.class_eval do
          define_method(:open_socket) do |_host, port|
            if port == Loopback::CONTROL_PORT
              Loopback::ControlSocket.new(control_client_io)
            else
              hub.open_data_pair(port)
            end
          end
          private :open_socket
        end
      end
    end
  end
end
