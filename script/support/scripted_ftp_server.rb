# frozen_string_literal: true

require "socket"

# 一个真实的、按脚本应答的 FTP 服务器：
# - 控制连接是真正的 TCP（USER/PASS/TYPE/PASV/EPSV/MLSD/NLST/RETR/QUIT）；
# - 数据走真正的被动模式数据连接（227/229 + 客户端回连）；
# - 每个数据命令按预先排好的 Exchange 队列应答，可模拟“清单走到一半失败”。
#
# 验证脚本用它驱动第 21/22/23 组与回切后的全部请求，
# 客户端使用的是仓库里未经改动的 Net::FTP。
#
# data_listener_factory 仅供无 TCP 绑定环境下的 socketpair 集成核对注入：
# 生产核对（script/verify_intake_scenario.rb）使用默认的真实 TCP 监听。
class ScriptedFtpServer
  # kind: :mlsd / :nlst / :retr；arg 是命令参数（"A"、"A/x" 等）。
  # lines: 清单/列表文本行（不含 CRLF）；bytes: RETR 原始字节。
  # abort: true 时只发送部分数据，随后关闭数据连接并在控制连接回 426。
  Exchange = Struct.new(:kind, :arg, :lines, :bytes, :abort, :partial_lines,
                        keyword_init: true) do
    def initialize(kind:, arg:, lines: nil, bytes: nil, abort: false, partial_lines: nil)
      super
    end
  end

  # 默认数据监听器：真实的本机回环 TCP 监听。
  class TcpDataListener
    def initialize(addr = "127.0.0.1")
      @server = TCPServer.new(addr, 0)
    end

    def port
      @server.local_address.ip_port
    end

    def accept
      @server.accept
    end

    def close
      @server.close rescue nil
    end
  end

  def initialize(exchanges, addr: "127.0.0.1", data_listener_factory: nil)
    @exchanges = exchanges.dup
    @requests = []
    @mutex = Mutex.new
    @fatal = nil
    @data_listener_factory = data_listener_factory
    @server = TCPServer.new(addr, 0)
    @port = @server.local_address.ip_port
    @thread = Thread.start { accept_loop }
  end

  attr_reader :port, :fatal

  def request_log
    @mutex.synchronize { @requests.dup }
  end

  def remaining_exchanges
    @exchanges.size
  end

  def close
    @server.close rescue nil
    @thread&.join(3)
  rescue StandardError
    nil
  end

  private

  def create_data_listener
    if @data_listener_factory
      @data_listener_factory.call
    else
      TcpDataListener.new
    end
  end

  def accept_loop
    control = @server.accept
    handle_control(control)
  rescue IOError, Errno::EBADF
    # 关闭服务器时的正常退出
  rescue StandardError => e
    @fatal = "#{e.class}: #{e.message}\n#{e.backtrace.first(5).join("\n")}"
  ensure
    control&.close rescue nil
  end

  def record(line)
    @mutex.synchronize { @requests << line }
  end

  def handle_control(sock)
    sock.print("220 ScriptedFtpServer ready (GSB1109 scenario).\r\n")
    data_listener = nil

    loop do
      line = sock.gets
      break if line.nil?
      line = line.chomp("\r\n")
      record(line)

      verb, arg = line.split(" ", 2)
      verb = verb.to_s.upcase

      case verb
      when "USER"
        sock.print("331 Please specify the password.\r\n")
      when "PASS"
        sock.print("230 Login successful.\r\n")
      when "TYPE"
        mode = arg.to_s.strip.upcase
        sock.print(mode == "A" ? "200 Switching to ASCII mode.\r\n"
                                : "200 Switching to Binary mode.\r\n")
      when "PASV"
        data_listener&.close rescue nil
        data_listener = create_data_listener
        port = data_listener.port
        sock.printf("227 Entering Passive Mode (127,0,0,1,%d,%d).\r\n",
                    port >> 8, port & 255)
      when "EPSV"
        data_listener&.close rescue nil
        data_listener = create_data_listener
        port = data_listener.port
        sock.printf("229 Entering Extended Passive Mode (|||%d|).\r\n", port)
      when "QUIT"
        sock.print("221 Goodbye.\r\n")
        break
      when "MLSD", "NLST", "RETR"
        exchange = next_exchange(verb.downcase.to_sym, arg.to_s)
        sock.print("150 Opening data connection.\r\n")

        data_listener ||= create_data_listener
        data_conn = data_listener.accept
        begin
          serve_data(data_conn, exchange)
        ensure
          data_conn.close rescue nil
          data_listener.close rescue nil
          data_listener = nil
        end

        if exchange.abort
          sock.print("426 Connection closed; transfer aborted.\r\n")
        else
          sock.print("226 Transfer complete.\r\n")
        end
      else
        sock.print("502 Command not implemented: #{verb}\r\n")
      end
    end
  rescue StandardError => e
    @fatal ||= "#{e.class}: #{e.message}\n#{e.backtrace.first(5).join("\n")}"
  end

  def next_exchange(kind, arg)
    exchange = @exchanges.shift
    unless exchange && exchange.kind == kind && exchange.arg == arg
      raise "脚本请求顺序不匹配：实际收到 #{kind.inspect} #{arg.inspect}，" \
            "队列下一个为 #{exchange&.kind.inspect} #{exchange&.arg.inspect}"
    end
    exchange
  end

  def serve_data(data_conn, exchange)
    if exchange.bytes
      data_conn.write(exchange.bytes)
      data_conn.flush
      return
    end

    lines =
      if exchange.abort && exchange.partial_lines
        exchange.partial_lines
      else
        exchange.lines || []
      end
    lines.each { |entry_line| data_conn.print(entry_line, "\r\n") }
    data_conn.flush

    if exchange.abort
      # 模拟“清单在结束前失败”：数据连接随即断开，控制连接稍后回 426。
      data_conn.close
    end
  end
end
