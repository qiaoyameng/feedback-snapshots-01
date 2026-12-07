# frozen_string_literal: true

require "socket"
require "net/ftp"
require_relative "freight_archive_scenario"

# A tiny scripted FTP server implementing just enough of the protocol for the
# freight archive scenario: USER/PASS, TYPE, PWD, CWD (with alias resolution
# and phase-dependent missing directory), PASV data connections, MLSD
# (with the NLST-only legacy directory and the phase-1 partial west list),
# NLST and RETR.
#
# It binds a loopback ephemeral port; tests that cannot bind TCP (some
# sandboxes) should omit themselves.
class FreightArchiveScenarioServer
  include FreightArchiveScenario

  attr_reader :port, :phase, :connections

  def initialize(phase: 1)
    @phase = phase
    @server = TCPServer.new("127.0.0.1", 0)
    @port = @server.local_address.ip_port
    @stopping = false
    @connections = []
    @thread = Thread.start do
      while !@stopping
        begin
          control = @server.accept
        rescue IOError, Errno::EBADF
          break
        end
        @connections << control
        begin
          handle_connection(control)
        rescue StandardError => error
          warn "[scenario-ftp] connection error: #{error.class}: #{error.message}"
        ensure
          control.close rescue nil
        end
      end
    end
  end

  def set_phase!(phase)
    @phase = phase
  end

  def close
    @stopping = true
    @server.close rescue nil
    @thread&.join(3)
  end

  private

  def handle_connection(sock)
    session = Session.new(sock, self)
    sock.print("220 FreightArchiveScenario FTP server ready\r\n")
    begin
      while (line = sock.gets)
        line = line.strip
        next if line.empty?
        command, argument = line.split(" ", 2)
        session.handle(command.upcase, argument.to_s)
        break if session.quit?
      end
    ensure
      session.close!
    end
  end

  class Session
    attr_reader :cwd, :quit

    def initialize(control, server)
      @control = control
      @server = server
      @cwd = "/"
      @quit = false
      @data_server = nil
    end

    def quit?
      @quit
    end

    def close!
      close_data_server!
    end

    def handle(command, argument)
      case command
      when "USER"
        reply("331 Please specify the password.")
      when "PASS"
        reply("230 Login successful.")
      when "TYPE"
        reply("200 Switching to #{argument == 'I' ? 'Binary' : 'ASCII'} mode.")
      when "NOOP"
        reply("200 NOOP command successful.")
      when "FEAT"
        reply("211-Features:\r\n MLST\r\n MLSD\r\n211 End")
      when "PWD", "XPWD"
        reply("257 \"#{@cwd}\" is the current directory")
      when "CWD"
        handle_cwd(argument)
      when "CDUP"
        @cwd = @cwd.sub(%r{/[^/]*\z}, "").empty? ? "/" : @cwd.sub(%r{/[^/]*\z}, "")
        reply("250 Directory successfully changed.")
      when "PASV"
        handle_pasv
      when "MLSD"
        handle_list(:mlsd, argument)
      when "NLST"
        handle_list(:nlst, argument)
      when "RETR"
        handle_retr(argument)
      when "QUIT"
        reply("221 Goodbye.")
        @quit = true
      else
        reply("502 Command #{command} not implemented.")
      end
    rescue StandardError => error
      close_data_server!
      reply("451 Local error: #{error.class}: #{error.message}")
    end

    private

    def reply(text)
      @control.print(text.end_with?("\r\n") ? text : "#{text}\r\n")
    end

    def handle_cwd(path)
      resolved = FreightArchiveScenario.resolve_path(path, @server.phase)
      if resolved.nil?
        reply("550 Failed to change directory: #{path}")
        return
      end
      @cwd = resolved
      reply("250 Directory successfully changed.")
    end

    def target_dir(argument)
      return @cwd if argument.nil? || argument.empty?
      FreightArchiveScenario.resolve_path(argument, @server.phase) || argument
    end

    def handle_pasv
      close_data_server!
      @data_server = TCPServer.new("127.0.0.1", 0)
      port = @data_server.local_address.ip_port
      reply("227 Entering Passive Mode (127,0,0,1,#{port.divmod(256).join(",")})")
    end

    def close_data_server!
      if @data_server
        @data_server.close rescue nil
        @data_server = nil
      end
    end

    def with_data_connection
      unless @data_server
        reply("425 Use PASV before data commands.")
        return false
      end
      data_server = @data_server
      @data_server = nil
      conn = data_server.accept
      begin
        yield conn
      ensure
        conn.close rescue nil
        data_server.close rescue nil
      end
      true
    end

    def handle_list(mode, argument)
      dir = target_dir(argument)
      spec = FreightArchiveScenario.dirs[dir]
      if spec.nil?
        close_data_server!
        reply("550 Directory not found: #{dir}")
        return
      end
      if mode == :mlsd && spec[:mlsd] == false
        close_data_server!
        reply("500 MLSD command not understood.")
        return
      end
      unless @data_server
        reply("425 Use PASV before data listing.")
        return
      end

      names = FreightArchiveScenario.visible_names(dir, @server.phase)
      reply("150 Here comes the directory listing.")
      return unless with_data_connection do |conn|
        if mode == :nlst
          names.each { |name| conn.print("#{name}\r\n") }
        else
          names.each { |name| conn.print(mlsd_line(dir, name)) }
        end
      end
      reply("226 Directory send OK.")
    end

    def mlsd_line(dir, name)
      child_path = "#{dir}/#{name}"
      if FreightArchiveScenario.dirs.key?(child_path)
        "Type=dir;Perm=flcdmpe;Size=0;Modify=20261208000000; #{name}\r\n"
      else
        content = FreightArchiveScenario.files[child_path] || ""
        "Type=file;Perm=r;Size=#{content.bytesize};" \
          "Modify=20261208000000; #{name}\r\n"
      end
    end

    def handle_retr(argument)
      path = argument.start_with?("/") ? argument : "#{@cwd}/#{argument}"
      content = FreightArchiveScenario.files[path]
      if content.nil?
        close_data_server!
        reply("550 Failed to open file: #{path}")
        return
      end
      unless @data_server
        reply("425 Use PASV before RETR.")
        return
      end
      reply("150 Opening BINARY mode data connection for #{path}.")
      return unless with_data_connection do |conn|
        conn.write(content)
      end
      reply("226 Transfer complete.")
    end
  end
end
