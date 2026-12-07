# frozen_string_literal: true

require "socket"

# UNIX socketpair 传输的 FTP 协议集成：
# ScriptedFtpServer 的控制连接与每个被动数据连接都走 socketpair，
# 客户端仍是仓库里未经修改的 Net::FTP（仅把数据回连 open_socket 桩到 pair）。
# 协议帧、PASV/227、150/226/426、数据收发与异常处理全部是真实代码路径。
module PairTransport
  class PairDataRegistry
    def initialize
      @mutex = Mutex.new
      @pending = {}
      @next_port = 20_000
    end

    def create_listener
      client_end, server_end = Socket.pair(:UNIX, :STREAM, 0)
      port = @mutex.synchronize do
        @next_port += 1
        @pending[@next_port] = client_end
        @next_port
      end
      PairDataListener.new(port, server_end)
    end

    def take_client(port)
      @mutex.synchronize { @pending.delete(port.to_i) }
    end
  end

  class PairDataListener
    def initialize(port, server_end)
      @port = port
      @server_end = server_end
    end

    attr_reader :port

    def accept
      @server_end
    end

    def close
      @server_end.close rescue nil
    end
  end

  class FakeRemoteAddress
    def ipv4?
      true
    end

    def ip_address
      "127.0.0.1"
    end
  end

  class FakeBareSocket
    def initialize(remote_address)
      @remote_address = remote_address
    end

    def remote_address
      @remote_address
    end
  end

  class PairFTP < Net::FTP
    def initialize(registry)
      super()
      @pair_registry = registry
    end

    def open_socket(_host, port)
      client_io = @pair_registry.take_client(port)
      raise "socketpair 数据端口 #{port} 未登记" if client_io.nil?
      client_io
    end
  end

  # 在 socketpair 传输上跑完整 ScenarioRunner，返回原始请求日志与服务器状态。
  def self.run_scenario(reporter:, checks:, state_dir:, seed_ledger_path:, exchanges: nil)
    registry = PairDataRegistry.new
    control_client, control_server = Socket.pair(:UNIX, :STREAM, 0)

    server = ScriptedFtpServer.allocate
    specs = exchanges || FtpIntake::ScenarioScript.exchange_specs
    server.instance_variable_set(:@exchanges,
      specs.map { |spec| ScriptedFtpServer::Exchange.new(**spec) })
    server.instance_variable_set(:@requests, [])
    server.instance_variable_set(:@mutex, Mutex.new)
    server.instance_variable_set(:@fatal, nil)
    server.instance_variable_set(:@data_listener_factory, -> { registry.create_listener })

    server_thread = Thread.new { server.send(:handle_control, control_server) }

    ftp = PairFTP.new(registry)
    ftp.read_timeout = 15
    ftp.instance_variable_set(:@bare_sock, FakeBareSocket.new(FakeRemoteAddress.new))
    ftp.send(:set_socket, Net::FTP::BufferedSocket.new(control_client, read_timeout: 15))
    ftp.login
    reporter.puts "PairFTP 已通过 socketpair 控制连接完成真实 Net::FTP 登录"

    runner = FtpIntake::ScenarioRunner.new(
      state_dir: state_dir,
      seed_ledger_path: seed_ledger_path,
      reporter: reporter,
      checks: checks
    )
    runner.run(ftp)

    begin
      ftp.quit
    rescue StandardError
      nil
    end
    ftp.close rescue nil
    server_thread.join(5)

    requests = server.request_log
    {
      requests: requests,
      fatal: server.fatal,
      thread_alive: server_thread.alive?,
      control_client: control_client,
      control_server: control_server
    }
  ensure
    control_client&.close rescue nil
    control_server&.close rescue nil
  end

  # 真实请求序列的通用断言（TCP 与 pair 两条通道共用）。
  def self.assert_request_log(checks, requests)
    data_commands = requests.select { |line| line =~ /\A(?:MLSD|NLST|RETR)\b/ }
    checks.check_eq("数据命令顺序与场景脚本完全一致（10 个数据交换）",
                    data_commands, FtpIntake::ScenarioScript::EXPECTED_DATA_COMMANDS)
    checks.check_eq("PASV 请求数=10（每个数据交换一个被动连接）",
                    requests.count { |line| line == "PASV" }, 10)
    checks.check_eq("MLSD 请求共 4 次（21-A、21-B、重放21-A、23-B）",
                    requests.count { |line| line =~ /\AMLSD\b/ }, 4)
    checks.check_eq("NLST 请求共 3 次（22-A、回切B、迟到旧件B）",
                    requests.count { |line| line =~ /\ANLST\b/ }, 3)
    checks.check_eq("RETR 请求共 3 次（A/x@22、B/x@24、B/x@20）",
                    requests.count { |line| line =~ /\ARETR\b/ }, 3)
    checks.check_true("会话以 QUIT 正常结束", requests.include?("QUIT"))
  end
end
