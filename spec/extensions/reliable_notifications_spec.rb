# frozen-string-literal: true

require 'stringio'
require 'fileutils'
require 'socket'

require_relative "spec_helper"
require_relative "../support/reliable_notifications/sqlite_shim_bootstrap"
require_relative "../../lib/sequel/extensions/reliable_notifications"
require_relative "../support/reliable_notifications/scripted_receiver"

describe "reliable_notifications extension" do
  before do
    ReliableNotificationSqliteBootstrap.load!
    Sequel.extension :reliable_notifications
    @tmpdir = Dir.mktmpdir("rn-spec-")
    @source_db_path = File.join(@tmpdir, "source.sqlite3")
    @receiver_db_path = File.join(@tmpdir, "receiver.sqlite3")

    @db = Sequel.connect("sqlite://#{@source_db_path}")
    @db.extension :reliable_notifications
    @db.create_table(:repair_facts) do
      primary_key :id
      String :batch_key
      Integer :version
      String :digest
    end
    @db.create_reliable_notification_tables!
    @outbox = @db.reliable_notifications_outbox

    @log = ReliableNotificationHarness::DeliveryLog.new
  end

  after do
    @db.disconnect rescue nil
    FileUtils.rm_rf(@tmpdir)
  end

  # Transport whose scripted outcomes are driven by a callable. Every delivery
  # is recorded so ordering can be asserted exactly.
  class ScriptedTransport < Sequel::ReliableNotifications::Transport
    attr_reader :deliveries

    def initialize(&block)
      @block = block || ->(_message, _attempt) { nil }
      @deliveries = []
    end

    def deliver(message, attempt:)
      @deliveries << [message.notification_id, message.batch_key, message.version, attempt]
      result = @block.call(message, attempt)
      case result
      when :missing
        raise Sequel::ReliableNotifications::AckMissing, "simulated ack loss for #{message.notification_id}"
      when :timeout
        raise Sequel::ReliableNotifications::AckTimeout, "simulated timeout for #{message.notification_id}"
      when Hash
        result
      else
        { 'ok' => true, 'notification_id' => message.notification_id, 'status' => 'applied' }
      end
    end
  end

  def enqueue_fact(batch_key, version, notification_id)
    @db.transaction do
      @db[:repair_facts].insert(batch_key: batch_key, version: version, digest: "digest-#{batch_key}-#{version}")
      @outbox.enqueue(
        batch_key: batch_key, version: version,
        payload: { 'batch_key' => batch_key, 'version' => version, 'digest' => "digest-#{batch_key}-#{version}" },
        notification_id: notification_id
      )
    end
  end

  it "persists one notification per committed batch/version with a stable identity" do
    identity = enqueue_fact("B1", 1, "nid-b1-v1")
    identity.must_equal "nid-b1-v1"

    row = @outbox["nid-b1-v1"]
    row[:batch_key].must_equal "B1"
    row[:version].must_equal 1
    row[:status].must_equal "pending"
    row[:attempts].must_equal 0
    row[:payload].must_match(/digest-B1-1/)

    proc { enqueue_fact("B1", 1, "nid-b1-v1-dup") }.must_raise Sequel::DatabaseError
    proc { enqueue_fact("B1", 1, "nid-b1-v1") }.must_raise Sequel::DatabaseError
  end

  it "removes the backfill and candidate notification when the outer transaction rolls back" do
    @db[:repair_facts].count.must_equal 0
    @db[:reliable_notifications].count.must_equal 0

    @db.transaction do
      enqueue_fact("B-ROLLBACK", 1, "nid-rollback")
      @db.transaction(savepoint: true) do
        @db[:repair_facts].where(batch_key: "B-ROLLBACK").update(digest: "released-savepoint")
      end
      raise Sequel::Rollback
    end

    @db[:repair_facts].where(batch_key: "B-ROLLBACK").count.must_equal 0
    @db[:reliable_notifications].where(notification_id: "nid-rollback").count.must_equal 0
  end

  it "discards an inner savepoint candidate while the outer transaction commits other facts" do
    @db.transaction do
      @db.transaction(savepoint: true) do
        enqueue_fact("B-INNER", 1, "nid-inner-candidate")
        raise Sequel::Rollback
      end
      enqueue_fact("B-OUTER", 1, "nid-outer-ok")
    end

    @db[:repair_facts].where(batch_key: "B-INNER").count.must_equal 0
    @db[:reliable_notifications].where(notification_id: "nid-inner-candidate").count.must_equal 0
    @db[:repair_facts].where(batch_key: "B-OUTER").count.must_equal 1
    @db[:reliable_notifications][notification_id: "nid-outer-ok"].must_be_instance_of Hash
  end

  it "recovery redelivers the original identity after ack loss and then marks it acknowledged" do
    enqueue_fact("B1", 1, "nid-b1-v1")

    failing = ScriptedTransport.new { |_m, _a| :missing }
    publisher = @db.reliable_notifications_publisher(failing)
    events = publisher.recover!
    events.length.must_equal 1
    events.first.outcome.must_equal :unacked
    events.first.error.must_match(/AckMissing/)
    @outbox["nid-b1-v1"][:status].must_equal "in_flight"
    @outbox["nid-b1-v1"][:attempts].must_equal 1
    failing.deliveries.must_equal [["nid-b1-v1", "B1", 1, 1]]

    healthy = ScriptedTransport.new
    restarted = @db.reliable_notifications_publisher(healthy)
    events = restarted.recover!
    events.first.outcome.must_equal :acked
    events.first.attempt.must_equal 2
    healthy.deliveries.must_equal [["nid-b1-v1", "B1", 1, 2]]
    @outbox["nid-b1-v1"][:status].must_equal "acked"
    @outbox["nid-b1-v1"][:attempts].must_equal 2
  end

  it "orders versions per batch and does not let a blocked batch stall other batches" do
    enqueue_fact("BLOCK", 1, "nid-block-v1")
    enqueue_fact("BLOCK", 2, "nid-block-v2")
    enqueue_fact("OTHER", 1, "nid-other-v1")

    transport = ScriptedTransport.new do |message, _attempt|
      message.notification_id == "nid-block-v1" ? :missing : {
        'ok' => true, 'notification_id' => message.notification_id, 'status' => 'applied'
      }
    end
    events = @db.reliable_notifications_publisher(transport).recover!

    transport.deliveries.map(&:first).must_equal %w[nid-block-v1 nid-other-v1]
    events.map { |e| [e.notification_id, e.outcome] }.must_equal [
      ["nid-block-v1", :unacked],
      ["nid-other-v1", :acked]
    ]
    @outbox["nid-block-v1"][:status].must_equal "in_flight"
    @outbox["nid-block-v2"][:status].must_equal "pending"
    @outbox["nid-other-v1"][:status].must_equal "acked"

    recovery = ScriptedTransport.new
    @db.reliable_notifications_publisher(recovery).recover!
    recovery.deliveries.map(&:first).must_equal %w[nid-block-v1 nid-block-v2]
    recovery.deliveries.map { |d| d[3] }.must_equal [2, 1]
    @outbox["nid-block-v1"][:status].must_equal "acked"
    @outbox["nid-block-v2"][:status].must_equal "acked"
  end

  it "keeps the same message identity and payload across redelivery" do
    enqueue_fact("B1", 1, "nid-b1-v1")
    row = @outbox["nid-b1-v1"]
    first = Sequel::ReliableNotifications::Message.from_row(row).to_envelope(attempt: 1)
    second = Sequel::ReliableNotifications::Message.from_row(row).to_envelope(attempt: 2)

    first['notification_id'].must_equal second['notification_id']
    first['batch_key'].must_equal second['batch_key']
    first['version'].must_equal second['version']
    first['payload'].must_equal second['payload']
    first['protocol'].must_equal Sequel::ReliableNotifications::PROTOCOL
    first['attempt'].must_equal 1
    second['attempt'].must_equal 2
  end

  it "applies a notification exactly once in the Inbox and reports duplicate by identity" do
    inbox_db = Sequel.connect("sqlite://#{@receiver_db_path}")
    inbox_db.extension :reliable_notifications
    inbox = inbox_db.reliable_notifications_inbox
    inbox.create_tables!

    calls = 0
    message = Sequel::ReliableNotifications::Message.new(
      notification_id: "nid-inbox-1", batch_key: "B1", version: 1,
      payload: { 'repair_count' => 3 }
    )

    receipt1 = inbox.receive(message) { |_m| calls += 1; "summary-1" }
    receipt1.status.must_equal :applied
    receipt1.to_ack['status'].must_equal "applied"

    receipt2 = inbox.receive(message) { |_m| calls += 1; "summary-2" }
    receipt2.status.must_equal :duplicate
    receipt2.reason.must_equal :notification_id
    receipt2.to_ack['status'].must_equal "duplicate"

    calls.must_equal 1
    inbox_db[:reliable_notification_inbox].count.must_equal 1
    inbox_db[:reliable_batch_versions].count.must_equal 1
    inbox_db.disconnect
  end

  it "treats the same batch/version under another identity as a duplicate version" do
    inbox_db = Sequel.connect("sqlite://#{@receiver_db_path}")
    inbox_db.extension :reliable_notifications
    inbox = inbox_db.reliable_notifications_inbox
    inbox.create_tables!

    first = Sequel::ReliableNotifications::Message.new(
      notification_id: "nid-version-a", batch_key: "B1", version: 7, payload: {}
    )
    inbox.receive(first) { "applied" }

    second = Sequel::ReliableNotifications::Message.new(
      notification_id: "nid-version-b", batch_key: "B1", version: 7, payload: {}
    )
    receipt = inbox.receive(second) { raise "business block must not run for duplicate version" }
    receipt.status.must_equal :duplicate
    receipt.reason.must_equal :version
    inbox_db[:reliable_batch_versions].count.must_equal 1
    inbox_db.disconnect
  end

  it "runs the full ack-loss -> restart -> duplicate -> ordered v2 flow through the scripted receiver" do
    receiver = ReliableNotificationHarness::ScriptedReceiver.new(
      db_path: @receiver_db_path,
      policy: ReliableNotificationHarness::ReceiverPolicy.new([['nid-b1-v1', 1, :drop]]),
      log: @log
    )
    enqueue_fact("B1", 1, "nid-b1-v1")
    p1 = @db.reliable_notifications_publisher(
      ReliableNotificationHarness::InProcessTransport.new(receiver, log: @log, read_timeout: 5)
    )
    events1 = p1.recover!
    events1.first.outcome.must_equal :unacked
    receiver.apply_call_count("B1", 1).must_equal 1
    receiver.close

    # Receiver restart with durable state and normal acks.
    restarted = ReliableNotificationHarness::ScriptedReceiver.new(
      db_path: @receiver_db_path,
      policy: ReliableNotificationHarness::ReceiverPolicy.new([]),
      log: @log
    )
    enqueue_fact("B1", 2, "nid-b1-v2")
    enqueue_fact("B2", 1, "nid-b2-v1")
    p2 = @db.reliable_notifications_publisher(
      ReliableNotificationHarness::InProcessTransport.new(restarted, log: @log, read_timeout: 5)
    )
    events2 = p2.recover!
    by_id = events2.group_by(&:notification_id)
    by_id["nid-b1-v1"].first.ack_status.must_equal "duplicate"
    by_id["nid-b1-v2"].first.ack_status.must_equal "applied"
    by_id["nid-b2-v1"].first.ack_status.must_equal "applied"
    restarted.apply_call_count("B1", 1).must_equal 1
    restarted.apply_call_count("B1", 2).must_equal 1
    restarted.apply_call_count("B2", 1).must_equal 1
    restarted.close

    @log.sends.map { |e| [e[:notification_id], e[:attempt], e[:outcome].to_s] }.must_equal [
      ["nid-b1-v1", 1, "ack_lost"],
      ["nid-b1-v1", 2, "acked"],
      ["nid-b1-v2", 1, "acked"],
      ["nid-b2-v1", 1, "acked"]
    ]
  end

  it "frames JSON lines through TcpReceiver#handle_connection and answers duplicates" do
    inbox_db = Sequel.connect("sqlite://#{@receiver_db_path}")
    inbox_db.extension :reliable_notifications
    inbox = inbox_db.reliable_notifications_inbox
    inbox.create_tables!
    receiver = Sequel::ReliableNotifications::TcpReceiver.new(
      inbox,
      policy: ->(_message, _attempt) { :ack },
      business_apply: ->(_message) { "aggregated" }
    )

    io = Class.new do
      def initialize(request)
        @input = StringIO.new(request)
        @output = StringIO.new
      end
      def gets
        @input.gets
      end
      def write(data)
        @output.write(data)
      end
      def close
      end
      def response
        @output.string
      end
    end.new(JSON.generate(
      'protocol' => Sequel::ReliableNotifications::PROTOCOL,
      'notification_id' => 'nid-frame-1', 'batch_key' => 'B1', 'version' => 1,
      'kind' => 'repair_backfilled', 'payload' => {}, 'attempt' => 1
    ) + "\n")

    receipt = receiver.handle_connection(io)
    receipt.status.must_equal :applied
    ack = JSON.parse(io.response)
    ack['ok'].must_equal true
    ack['status'].must_equal 'applied'
    ack['notification_id'].must_equal 'nid-frame-1'

    duplicate_io = Class.new do
      def initialize(request)
        @input = StringIO.new(request)
        @output = StringIO.new
      end
      def gets
        @input.gets
      end
      def write(data)
        @output.write(data)
      end
      def close
      end
      def response
        @output.string
      end
    end.new(JSON.generate(
      'protocol' => Sequel::ReliableNotifications::PROTOCOL,
      'notification_id' => 'nid-frame-1', 'batch_key' => 'B1', 'version' => 1,
      'kind' => 'repair_backfilled', 'payload' => {}, 'attempt' => 2
    ) + "\n")
    receiver.handle_connection(duplicate_io)
    JSON.parse(duplicate_io.response)['status'].must_equal 'duplicate'
    inbox_db.disconnect
  end

  it "exchanges the real JSON-line protocol over socketpairs, including ack loss and duplicate" do
    inbox_db = Sequel.connect("sqlite://#{@receiver_db_path}")
    inbox_db.extension :reliable_notifications
    inbox = inbox_db.reliable_notifications_inbox
    inbox.create_tables!

    behavior_script = ->(_message, _attempt) { :ack }
    receiver = Sequel::ReliableNotifications::TcpReceiver.new(
      inbox,
      policy: ->(message, attempt) { behavior_script.call(message, attempt) },
      business_apply: ->(_message) { "aggregated" }
    )

    pair_transport_class = Class.new(Sequel::ReliableNotifications::TcpTransport) do
      def initialize(pair_socket)
        super("127.0.0.1", 0, read_timeout: 5)
        @pair_socket = pair_socket
      end

      private

      def connect_socket
        @pair_socket
      end
    end

    exchange = lambda do |notification_id, attempt, version = 1|
      server_end, client_end = Socket.pair(:UNIX, :STREAM, 0)
      transport = pair_transport_class.new(client_end)
      thread = Thread.new { receiver.handle_connection(server_end) }
      message = Sequel::ReliableNotifications::Message.new(
        notification_id: notification_id, batch_key: "B-PAIR", version: version, payload: { 'x' => 1 }
      )
      result = begin
        ack = transport.deliver(message, attempt: attempt)
        [:ack, ack]
      rescue Sequel::ReliableNotifications::AckMissing => e
        [:missing, e.message]
      end
      thread.join(3)
      result
    end

    status, ack = exchange.call("nid-pair-1", 1)
    status.must_equal :ack
    ack['status'].must_equal 'applied'

    # Redeliver the same identity over a fresh socket pair: receiver dedupes.
    status, ack = exchange.call("nid-pair-1", 2)
    status.must_equal :ack
    ack['status'].must_equal 'duplicate'
    inbox_db[:reliable_notification_inbox].where(notification_id: "nid-pair-1").count.must_equal 1

    # New identity/version whose receiver applies then drops the ack (simulated exit).
    behavior_script = ->(_message, _attempt) { :drop }
    status, error = exchange.call("nid-pair-2", 1, 2)
    status.must_equal :missing
    error.must_match(/without acknowledging/)
    inbox_db[:reliable_batch_versions].where(batch_key: "B-PAIR").count.must_equal 2

    inbox_db.disconnect
  end

  it "delivers over a real loopback TCP socket when the platform permits bind" do
    skip "loopback TCP bind is unavailable in this sandbox" unless ReliableNotificationHarness.tcp_available?

    receiver = ReliableNotificationHarness::ScriptedReceiver.new(
      db_path: @receiver_db_path,
      policy: ReliableNotificationHarness::ReceiverPolicy.new([]),
      log: @log
    )
    server = ReliableNotificationHarness::TcpScriptedReceiver.new(receiver)
    transport = Sequel::ReliableNotifications::TcpTransport.new("127.0.0.1", server.port, read_timeout: 5)
    enqueue_fact("B-TCP", 1, "nid-tcp-1")
    events = @db.reliable_notifications_publisher(transport).recover!
    events.first.outcome.must_equal :acked
    events.first.ack_status.must_equal "applied"
    receiver.apply_call_count("B-TCP", 1).must_equal 1
    server.stop
    receiver.close
  end
end
