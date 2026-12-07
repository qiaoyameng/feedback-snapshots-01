# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path("../lib", __dir__))

require "test/unit"
require "fileutils"
require "tmpdir"
require "digest"
require "socket"
require "thread"

require_relative "../lib/ftp_arrival_ledger"

class FtpArrivalLedgerTest < Test::Unit::TestCase
  SERVER_ADDR =
    begin
      Addrinfo.getaddrinfo("127.0.0.1", 0, nil, :STREAM)[0].ip_address
    rescue SocketError
      "127.0.0.1"
    end

  X = "X".b
  Y = ("Y" * 32).b
  Z = "Z".b
  SUPPLIER_A = "甲"
  SUPPLIER_B = "乙"
  DIRECTORY = "到货目录"
  ARCHIVE = "1"
  REPORT_ID = "FIN-REPORT-001"

  def setup
    @tmpdir = Dir.mktmpdir("ftp-arrival-ledger-")
    @ledger_root = File.join(@tmpdir, "ledger-originals")
    @ftp_root = File.join(@tmpdir, "ftp-service-root")
    FileUtils.mkdir_p(@ftp_root)
    @ledger = FtpArrivalLedger::Ledger.new(root: @ledger_root)
    @services = []
  end

  def teardown
    @services.each { |service| service.shutdown }
    FileUtils.remove_entry(@tmpdir) rescue nil
  end

  def digest_of(bytes)
    FtpArrivalLedger.digest_of(bytes)
  end

  # ---------------------------------------------------------------------------
  # Domain semantics without sockets
  # ---------------------------------------------------------------------------

  def test_two_suppliers_share_one_byte_original
    result_a = @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY,
                                archive_no: ARCHIVE, revision: 1, content: X)
    result_b = @ledger.sign_off(supplier: SUPPLIER_B, directory: DIRECTORY,
                                archive_no: ARCHIVE, revision: 1, content: X)

    assert_equal(result_a.signoff.digest, result_b.signoff.digest)
    assert_equal(1, @ledger.store.digests.size)
    assert_equal(2, @ledger.signoff_count)
    assert_equal(X, @ledger.store.read(result_a.signoff.digest))
  end

  def test_signoff_records_carry_supplier_directory_archive_and_revision
    signoff = @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY,
                                archive_no: "一号档", revision: 7, content: Y).signoff

    assert_equal(SUPPLIER_A, signoff.supplier)
    assert_equal(DIRECTORY, signoff.directory)
    assert_equal("一号档", signoff.archive_no)
    assert_equal(7, signoff.revision)
    assert_equal("226", signoff.receipt_code)
  end

  def test_current_points_to_highest_successful_revision_regardless_of_order
    @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 1, content: X)
    @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 3, content: Z)
    late_rev2 = @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 2, content: Y)

    current = @ledger.current(SUPPLIER_A, DIRECTORY, ARCHIVE)
    assert_equal(3, current.revision.to_i)
    assert_equal(Z, @ledger.read_current(SUPPLIER_A, DIRECTORY, ARCHIVE))

    history = @ledger.history(SUPPLIER_A, DIRECTORY, ARCHIVE)
    assert_equal([1, 2, 3], history.map { |signoff| signoff.revision.to_i })
    assert_includes(history.map(&:digest), late_rev2.signoff.digest)
  end

  def test_replaying_success_receipt_is_idempotent
    first = @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY,
                             archive_no: ARCHIVE, revision: 1, content: X)
    receipt = FtpArrivalLedger::Receipt.new(
      supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 1,
      digest: first.signoff.digest, size: X.bytesize, code: "226"
    )

    replay = @ledger.replay_receipt(receipt)
    assert_false(replay.created?)
    assert_equal(1, @ledger.signoff_count)
    assert_equal(2, @ledger.reference_count(first.signoff.digest))
  end

  def test_non_success_receipt_creates_nothing
    receipt = FtpArrivalLedger::Receipt.new(
      supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 9,
      digest: "deadbeef", code: "426", message: "Connection closed; transfer aborted"
    )
    assert_raise(FtpArrivalLedger::ReceiptRejectedError) do
      @ledger.record_receipt(receipt)
    end
    assert_equal(0, @ledger.signoff_count)
    assert_equal([], @ledger.store.digests)
  end

  def test_published_report_pins_original_and_survives_withdrawal
    @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 1, content: X)
    report = @ledger.freeze_report(REPORT_ID, supplier: SUPPLIER_A, directory: DIRECTORY,
                                   archive_no: ARCHIVE, revision: 1)

    assert_equal(X, @ledger.read_report(REPORT_ID))
    assert_equal(report.digest, digest_of(X))

    @ledger.withdraw_revision(SUPPLIER_A, DIRECTORY, ARCHIVE, 1)
    assert(@ledger.find_signoff(SUPPLIER_A, DIRECTORY, ARCHIVE, 1).withdrawn?)
    assert_equal(X, @ledger.read_report(REPORT_ID))
    assert(@ledger.verify_report(REPORT_ID, X))
  end

  def test_revoking_report_releases_only_that_report_reference
    signoff_a = @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 1, content: X)
    @ledger.sign_off(supplier: SUPPLIER_B, directory: DIRECTORY, archive_no: ARCHIVE, revision: 1, content: X)
    @ledger.freeze_report(REPORT_ID, supplier: SUPPLIER_A, directory: DIRECTORY,
                          archive_no: ARCHIVE, revision: 1)
    other = @ledger.freeze_report("REPORT-2", supplier: SUPPLIER_B, directory: DIRECTORY,
                                  archive_no: ARCHIVE, revision: 1)

    digest_x = signoff_a.signoff.digest
    assert_equal(6, @ledger.reference_count(digest_x))

    @ledger.revoke_report(REPORT_ID)
    entries = @ledger.reference_entries(digest_x)
    assert_false(entries.any? { |kind, holder| kind == :report && holder == REPORT_ID })
    assert(entries.any? { |kind, holder| kind == :report && holder == "REPORT-2" })
    assert_raise(FtpArrivalLedger::ReportRevokedError) { @ledger.read_report(REPORT_ID) }
    assert_equal(X, @ledger.read_report("REPORT-2"))

    @ledger.revoke_report("REPORT-2")
    assert_equal(4, @ledger.reference_count(digest_x)) # two history + two current pointers
    assert(@ledger.referenced?(digest_x))
  end

  def test_gc_reclaims_only_originals_without_history_current_or_report_refs
    @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 1, content: X)
    @ledger.sign_off(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE, revision: 2, content: Y)
    orphan = @ledger.store.put("orphan-with-no-references")

    result = @ledger.gc!
    assert_includes(result.reclaimed_digests, orphan)
    assert_false(@ledger.store.exists?(orphan))
    assert(@ledger.store.exists?(digest_of(X)))
    assert(@ledger.store.exists?(digest_of(Y)))
  end

  def test_filesystem_store_persists_originals_as_content_addressed_files
    root = File.join(@tmpdir, "fs-store")
    store = FtpArrivalLedger::ContentStore.new(root)
    digest = store.put(X)
    path = store.object_path(digest)
    assert(File.file?(path))
    assert_equal(X, File.binread(path))
    assert_equal(digest, File.basename(path))

    store.delete(digest)
    assert_false(File.exist?(path))
  end

  def test_gateway_wraps_transport_failure_without_signoff
    failing_ftp = Class.new do
      attr_accessor :last_response_code, :last_response

      def connect(_host, _port); end
      def login(_user, _pass); end
      def passive=(value); end
      def use_pasv_ip=(value); end
      def close; end
      def storbinary(_command, _io, _blocksize)
        raise Errno::EPIPE, "data connection terminated"
      end
    end.new

    gateway = FtpArrivalLedger::FtpGateway.new(
      ledger: @ledger, ftp_factory: -> { failing_ftp }
    )
    assert_raise(FtpArrivalLedger::IncompleteUploadError) do
      gateway.deliver(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE,
                      revision: 2, content: Y, remote_path: "staging/rev-2.part")
    end
    assert_equal(0, @ledger.signoff_count)
    assert_false(@ledger.store.exists?(digest_of(Y)))
  end

  def test_net_ftp_namespace_shim_loads
    require "net/ftp/arrival_ledger"
    assert_equal(FtpArrivalLedger::Ledger, Net::FTP::ArrivalLedger)
    assert_equal(FtpArrivalLedger::FtpGateway, Net::FTP::ArrivalGateway)
  end

  # ---------------------------------------------------------------------------
  # Full narrative against a real loopback TCP FTP service
  # ---------------------------------------------------------------------------

  def test_full_scenario_over_local_tcp_ftp_service
    service = ScriptedArrivalFtpService.new(@ftp_root) { |path| path.include?(".part") ? { drop_after: 8 } : {} }
    @services << service

    gateway = FtpArrivalLedger::FtpGateway.new(
      ledger: @ledger,
      host: SERVER_ADDR,
      port: service.port,
      username: "supplier",
      password: "secret",
      passive: true
    )

    # 甲、乙一号档首版都是 X。
    ax1 = gateway.deliver(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE,
                          revision: 1, content: X, remote_path: "arrivals/甲/1/rev-1", blocksize: 4)
    bx1 = gateway.deliver(supplier: SUPPLIER_B, directory: DIRECTORY, archive_no: ARCHIVE,
                          revision: 1, content: X, remote_path: "arrivals/乙/1/rev-1", blocksize: 4)
    assert(ax1.created?)
    assert(bx1.created?)
    assert_equal(ax1.signoff.digest, bx1.signoff.digest)
    assert_equal(1, @ledger.store.digests.size)

    # 先冻结一份使用甲首版的报表。
    report = @ledger.freeze_report(REPORT_ID, supplier: SUPPLIER_A, directory: DIRECTORY,
                                  archive_no: ARCHIVE, revision: 1)
    assert_equal(X, @ledger.read_report(REPORT_ID))

    # 甲三版 Z 先完成且收到 FTP 成功回复。
    z3 = gateway.deliver(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE,
                         revision: 3, content: Z, remote_path: "arrivals/甲/1/rev-3", blocksize: 4)
    assert(z3.created?)
    assert_equal("226", z3.receipt.code)
    assert_equal(3, @ledger.current(SUPPLIER_A, DIRECTORY, ARCHIVE).revision.to_i)
    assert_equal(Z, @ledger.read_current(SUPPLIER_A, DIRECTORY, ARCHIVE))

    # 甲二版 Y 先写到临时区；传输断开，未收到成功回复。
    count_before_half = @ledger.signoff_count
    half_error = assert_raise(FtpArrivalLedger::IncompleteUploadError) do
      gateway.deliver(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE,
                      revision: 2, content: Y, remote_path: "staging/甲/1/rev-2.part", blocksize: 4)
    end
    assert_match(/did not receive a success reply/, half_error.message)

    half_event = service.stor_events.find { |event| event[:path].end_with?(".part") }
    assert_not_nil(half_event, "scripted service should record the half STOR")
    assert(half_event[:dropped])
    assert_equal(8, half_event[:bytes])
    partial_path = File.join(@ftp_root, "staging/甲/1/rev-2.part")
    assert(File.file?(partial_path), "the half piece should remain in the service temp area")
    assert_equal(Y.byteslice(0, 8), File.binread(partial_path))

    assert_equal(count_before_half, @ledger.signoff_count)
    assert_false(@ledger.store.exists?(digest_of(Y)))
    assert_equal(0, @ledger.reference_count(digest_of(Y)))

    # 二版完整重传成功。
    y2 = gateway.deliver(supplier: SUPPLIER_A, directory: DIRECTORY, archive_no: ARCHIVE,
                         revision: 2, content: Y, remote_path: "arrivals/甲/1/rev-2", blocksize: 4)
    assert(y2.created?)
    assert_equal(2, y2.signoff.revision.to_i)
    assert_equal(Y, @ledger.store.read(y2.signoff.digest))

    # 重放甲首版的成功回单（来自真实 226 应答）。
    replay = @ledger.replay_receipt(ax1.receipt)
    assert_false(replay.created?)
    assert_equal(4, @ledger.signoff_count)

    # 当前甲读 Z，乙读 X；历史可查到实际收到的二版。
    assert_equal(Z, @ledger.read_current(SUPPLIER_A, DIRECTORY, ARCHIVE))
    assert_equal(X, @ledger.read_current(SUPPLIER_B, DIRECTORY, ARCHIVE))
    history_a = @ledger.history(SUPPLIER_A, DIRECTORY, ARCHIVE)
    assert_equal([1, 2, 3], history_a.map { |signoff| signoff.revision.to_i })
    assert_equal(Y, @ledger.store.read(history_a.find { |signoff| signoff.revision.to_i == 2 }.digest))

    # 乙改发 Y，与甲二版同字节共享。
    b_y2 = gateway.deliver(supplier: SUPPLIER_B, directory: DIRECTORY, archive_no: ARCHIVE,
                           revision: 2, content: Y, remote_path: "arrivals/乙/1/rev-2", blocksize: 4)
    assert(b_y2.created?)
    assert_equal(y2.signoff.digest, b_y2.signoff.digest)
    assert_equal(Y, @ledger.read_current(SUPPLIER_B, DIRECTORY, ARCHIVE))
    assert_equal([digest_of(X), digest_of(Y), digest_of(Z)].sort, @ledger.store.digests.sort)

    # 甲乙撤回首版；财务仍能核 X。
    @ledger.withdraw_revision(SUPPLIER_A, DIRECTORY, ARCHIVE, 1)
    @ledger.withdraw_revision(SUPPLIER_B, DIRECTORY, ARCHIVE, 1)
    assert(@ledger.verify_report(REPORT_ID, X))
    assert_equal(X, @ledger.read_report(REPORT_ID))

    # 撤销财务报表，释放报表引用；GC 只回收无引用原件。
    @ledger.revoke_report(REPORT_ID)
    orphan = @ledger.store.put("unreferenced-original")
    gc_result = @ledger.gc!
    assert_includes(gc_result.reclaimed_digests, orphan)

    [X, Y, Z].each do |payload|
      digest = digest_of(payload)
      assert(@ledger.store.exists?(digest), "#{payload[0]} original must survive GC")
      assert(@ledger.referenced?(digest), "#{payload[0]} still has history/current references")
    end
    assert_equal(2, @ledger.reference_count(digest_of(X)))

    # Filesystem-backed originals for X/Y/Z are still on disk after GC.
    [digest_of(X), digest_of(Y), digest_of(Z)].each do |digest|
      assert(File.file?(@ledger.store.object_path(digest)))
    end

    # Every completed STOR the service answered with 226 is recorded complete.
    completed = service.stor_events.reject { |event| event[:dropped] }
    completed_paths = completed.map { |event| event[:path] }.sort
    assert_equal(
      [
        "arrivals/甲/1/rev-1", "arrivals/甲/1/rev-2", "arrivals/甲/1/rev-3",
        "arrivals/乙/1/rev-1", "arrivals/乙/1/rev-2"
      ].sort,
      completed_paths
    )
  end
end

# Minimal scripted FTP service over real loopback TCP. It implements the
# small command subset (USER/PASS/TYPE/PASV/STOR/QUIT) needed by the ledger
# gateway and can cut a STOR short without sending 226.
class ScriptedArrivalFtpService
  def initialize(root, policy = nil, &block)
    @root = root
    @policy = policy || block || (->(_path) { {} })
    @stor_events = []
    @mutex = Mutex.new
    @server = TCPServer.new(FtpArrivalLedgerTest::SERVER_ADDR, 0)
    @port = @server.addr[1]
    @shutdown = false
    @accept_thread = Thread.new { accept_loop }
  end

  attr_reader :port

  def stor_events
    @mutex.synchronize { @stor_events.dup }
  end

  def shutdown
    @shutdown = true
    @server.close rescue nil
    @accept_thread.join(3) rescue nil
    @accept_thread.kill rescue nil
  end

  private

  def accept_loop
    until @shutdown
      client = @server.accept
      Thread.new(client) { |sock| handle_control(sock) }
    end
  rescue IOError, Errno::EBADF
    # Listener closed during teardown.
  end

  def handle_control(sock)
    sock.print("220 Scripted arrival FTP service ready\r\n")
    data_server = nil
    while (line = sock.gets)
      line = line.chomp
      case line
      when /\AUSER /
        sock.print("331 Please specify the password.\r\n")
      when /\APASS /
        sock.print("230 Login successful.\r\n")
      when /\ATYPE /
        sock.print("200 Switching to Binary mode.\r\n")
      when /\AQUIT/i
        sock.print("221 Goodbye.\r\n")
        break
      when /\APASV\z/
        data_server = open_data_listener(sock)
      when /\ASTOR (.+)\z/
        handle_stor(sock, $1.strip, data_server)
        data_server = nil
      else
        sock.print("200 Command okay.\r\n")
      end
    end
  rescue StandardError
    # A scripted disconnect is expected for the half-upload case; the test
    # asserts ledger state rather than server thread health.
  ensure
    data_server&.close rescue nil
    sock.close rescue nil
  end

  def open_data_listener(control)
    listener = TCPServer.new(FtpArrivalLedgerTest::SERVER_ADDR, 0)
    high, low = listener.addr[1].divmod(256)
    control.printf("227 Entering Passive Mode (127,0,0,1,%d,%d)\r\n", high, low)
    listener
  end

  def handle_stor(control, path, data_server)
    data = data_server.accept
    data_server.close rescue nil
    control.print("150 Opening BINARY mode data connection for #{path}\r\n")

    decision = @policy.call(path) || {}
    destination = File.join(@root, path)
    FileUtils.mkdir_p(File.dirname(destination))
    received = String.new.force_encoding(Encoding::ASCII_8BIT)

    if decision[:drop_after]
      limit = decision[:drop_after].to_i
      while received.bytesize < limit
        chunk = data.read(limit - received.bytesize)
        break if chunk.nil? || chunk.empty?

        received << chunk
      end
      File.binwrite(destination, received)
      record_event(path, received.bytesize, true)
      data.close rescue nil
      control.close rescue nil # Intentionally no 226: no success reply.
    else
      File.open(destination, "wb") do |file|
        while (chunk = data.read(16_384))
          file.write(chunk)
          received << chunk
        end
      end
      record_event(path, received.bytesize, false)
      data.close rescue nil
      control.print("226 Transfer complete.\r\n")
    end
  rescue StandardError
    # Surface protocol/transfer errors to the waiting client where possible.
    control.print("451 Transfer aborted\r\n") rescue nil
  ensure
    data&.close rescue nil
  end

  def record_event(path, bytes, dropped)
    @mutex.synchronize do
      @stor_events << { path: path, bytes: bytes, dropped: dropped }
    end
  end
end
