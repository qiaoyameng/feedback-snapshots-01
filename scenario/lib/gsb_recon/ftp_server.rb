# frozen_string_literal: true

require "socket"
require "fileutils"
require "time"

module GsbRecon
  # Minimal FTP server implementing the command subset used by the
  # reconciliation client: USER/PASS, SYST/FEAT, PWD/CWD, TYPE, NOOP,
  # PASV/EPSV, LIST/NLST, RETR, SIZE, MDTM, QUIT.
  #
  # The session handler is transport-agnostic: the control connection is any
  # IO with gets/puts, and +data_factory+ returns passive data channels
  # responding to +port+, +accept_io+ and +close+.
  module FtpServer
    MONTHS = %w[Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec].freeze

    class Session
      def initialize(root, command_trace: nil)
        @root = File.expand_path(root)
        @cwd = "/"
        @data_channel = nil
        @command_trace = command_trace
      end

      def serve(control_io, data_factory:)
        @io = control_io
        @data_factory = data_factory
        write("220 GSB1109-PERSONAL-62848 scenario FTP server ready; root=#{@root}")
        loop do
          line = @io.gets
          break if line.nil?
          line = line.to_s.sub(/(\r\n|\n|\r)\z/, "")
          next if line.empty?
          trace_command(line)
          handle(line)
        end
      rescue IOError, Errno::EPIPE, Errno::ECONNRESET, EOFError
        # client closed
      ensure
        close_data_channel
        @io.close rescue nil if @io.respond_to?(:closed?) && !@io.closed?
      end

      private

      def trace_command(line)
        return unless @command_trace
        @command_trace << line
      rescue StandardError
        nil
      end

      def write(response)
        @io.write(response + "\r\n")
        @io.flush rescue nil
      end

      def handle(line)
        command, argument = line.split(/\s+/, 2)
        argument = argument.to_s.strip
        case command.upcase
        when "USER"
          write("331 Please specify the password for #{argument}")
        when "PASS"
          write("230 Login successful")
        when "QUIT"
          write("221 Goodbye")
          @io.close rescue nil
        when "SYST"
          write("215 UNIX Type: L8")
        when "FEAT"
          write("211-Features:")
          write(" PASV")
          write(" EPSV")
          write(" SIZE")
          write(" MDTM")
          write("211 End")
        when "TYPE"
          write("200 Type set to #{argument.upcase.start_with?("A") ? "A" : "I"}")
        when "NOOP"
          write("200 NOOP command successful")
        when "PWD", "XPWD"
          write(%Q{257 "#{@cwd}" is the current directory})
        when "CWD", "XCWD"
          target = resolve(argument.empty? ? "/" : argument)
          if File.directory?(target)
            @cwd = virtual_path(target)
            write("250 Directory successfully changed")
          else
            write("550 CWD failed: #{argument}: No such directory")
          end
        when "PASV"
          open_passive
        when "EPSV"
          open_extended_passive
        when "LIST", "NLST"
          send_listing(argument.empty? ? @cwd : argument, names_only: command.upcase == "NLST")
        when "RETR"
          send_file(argument)
        when "SIZE"
          target = resolve(argument)
          if File.file?(target)
            write("213 #{File.size(target)}")
          else
            write("550 SIZE failed: #{argument}: No such file")
          end
        when "MDTM"
          target = resolve(argument)
          if File.file?(target)
            write("213 #{File.mtime(target).utc.strftime("%Y%m%d%H%M%S")}")
          else
            write("550 MDTM failed: #{argument}: No such file")
          end
        when "PORT", "EPRT"
          write("502 Active mode is not used by this scenario; use passive mode")
        else
          write("502 Command not implemented: #{command}")
        end
      rescue StandardError => e
        write("451 Requested action aborted: #{e.class}: #{e.message}")
      end

      def open_passive
        close_data_channel
        @data_channel = @data_factory.open_passive
        high, low = @data_channel.port.divmod(256)
        write("227 Entering Passive Mode (127,0,0,1,#{high},#{low})")
      end

      def open_extended_passive
        close_data_channel
        @data_channel = @data_factory.open_passive
        write("229 Entering Extended Passive Mode (|||#{@data_channel.port}|)")
      end

      def send_listing(path_arg, names_only:)
        target = resolve(path_arg)
        unless File.directory?(target)
          if File.file?(target)
            entries = [File.basename(target)]
            return send_data_payload(entries.join("\r\n") + "\r\n", "list")
          end
          write("550 LIST failed: #{path_arg}: No such directory")
          return
        end
        names = Dir.children(target).sort
        payload = if names_only
                    names.join("\r\n") + "\r\n"
                  else
                    names.map { |name| format_listing_entry(target, name) }.join("\r\n") + "\r\n"
                  end
        send_data_payload(payload, "directory listing")
      end

      def send_file(path_arg)
        path = path_arg.delete_prefix('"').delete_suffix('"')
        target = resolve(path)
        unless File.file?(target)
          write("550 RETR failed: #{path}: No such file")
          return
        end
        bytes = File.binread(target)
        write("150 Opening BINARY mode data connection for #{File.basename(target)} (#{bytes.bytesize} bytes)")
        data_io = accept_data_channel
        return unless data_io
        data_io.write(bytes)
        data_io.close
        @data_channel&.close
        @data_channel = nil
        write("226 Transfer complete")
      end

      def send_data_payload(payload, label)
        write("150 Opening data connection for #{label}")
        data_io = accept_data_channel
        return unless data_io
        data_io.write(payload)
        data_io.close
        @data_channel&.close
        @data_channel = nil
        write("226 Transfer complete")
      end

      def accept_data_channel
        raise "no passive data channel" unless @data_channel
        @data_channel.accept_io
      rescue StandardError => e
        write("425 Cannot open data connection: #{e.class}: #{e.message}")
        nil
      end

      def close_data_channel
        @data_channel&.close
        @data_channel = nil
      rescue StandardError
        nil
      end

      def resolve(path)
        if path.start_with?("/")
          relative = path.sub(/\A\//, "")
        else
          base = @cwd == "/" ? "" : @cwd.sub(/\A\//, "")
          relative = File.join(base, path)
        end
        full = File.expand_path(File.join(@root, relative))
        unless full == @root || full.start_with?(@root + File::SEPARATOR)
          raise "path escapes FTP root: #{path}"
        end
        full
      end

      def virtual_path(full)
        "/" + full.sub(/\A#{Regexp.escape(@root)}\/?/, "")
      end

      def format_listing_entry(directory, name)
        full = File.join(directory, name)
        stat = File.stat(full)
        type = stat.directory? ? "d" : "-"
        mode = format_mode(stat.mode)
        size = stat.size.to_s.rjust(12)
        month = MONTHS[stat.mtime.month - 1]
        day = stat.mtime.day.to_s.rjust(2)
        time = format("%02d:%02d", stat.mtime.hour, stat.mtime.min)
        "#{type}#{mode}  1 ftp  ftp #{size} #{month} #{day} #{time} #{name}"
      end

      def format_mode(mode)
        bits = [
          [0o400, "r"], [0o200, "w"], [0o100, "x"],
          [0o040, "r"], [0o020, "w"], [0o010, "x"],
          [0o004, "r"], [0o002, "w"], [0o001, "x"]
        ]
        bits.map { |bit, char| (mode & bit).zero? ? "-" : char }.join
      end
    end

    # Real TCP passive factory for `scenario/bin/ftp_fixture_server.rb`.
    class TcpDataChannel
      def initialize(server)
        @server = server
      end

      def port
        @server.addr[1]
      end

      def accept_io
        @server.accept
      end

      def close
        @server.close rescue nil
      end
    end

    class TcpDataFactory
      def open_passive
        TcpDataChannel.new(TCPServer.new("127.0.0.1", 0))
      end
    end

    def self.run_tcp(root:, host: "127.0.0.1", port: 2121, command_trace: nil)
      control = TCPServer.new(host, port)
      actual_port = control.addr[1]
      $stderr.puts "GSB scenario FTP server listening on #{host}:#{actual_port} root=#{root}"
      loop do
        client = control.accept
        Thread.new(client) do |io|
          Session.new(root, command_trace: command_trace).serve(io, data_factory: TcpDataFactory.new)
        rescue StandardError => e
          $stderr.puts "session error: #{e.class}: #{e.message}"
        end
      end
    ensure
      control&.close rescue nil
    end
  end
end
